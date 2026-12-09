"""Bounded parallel v2 chunks. One coordinator lends its exclusive fence fd."""
from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shlex
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

from sandbox.core import _remote
from sandbox.transports.chunk_connections import UploadConnections, ConnectionFailure
from sandbox.transports.chunk_failures import worker_failure
from sandbox.hosting import local_images, chunk_upload, blob_delta
from sandbox.resources.storage_floor import RESERVATION_RELEASE_PROGRAM
from sandbox.transports.remote_local_images import RemoteLocalImageError
from sandbox.transports import remote_local_images as transport

CHUNK_BYTES=8*1048576
PROGRAM=RESERVATION_RELEASE_PROGRAM+chunk_upload.RUNTIME_PROGRAM


def manifest_for(archive: Path, context: dict) -> dict:
    whole=hashlib.sha256();chunks=[];offset=0
    with archive.open('rb') as source:
        while True:
            data=source.read(CHUNK_BYTES)
            if not data:break
            whole.update(data)
            chunks.append({'index':len(chunks),'offset':offset,'bytes':len(data),'sha256':'sha256:'+hashlib.sha256(data).hexdigest()})
            offset+=len(data)
    if offset!=context['archive_bytes'] or 'sha256:'+whole.hexdigest()!=context['bundle_digest'] or len(chunks)>8192:
        raise RemoteLocalImageError('local_images_archive_changed')
    result={'schema':1,'context':context,'chunk_bytes':CHUNK_BYTES,'chunks':chunks}
    if len(json.dumps(result).encode())>2097151:raise RemoteLocalImageError('local_images_receipt_invalid')
    return result


def manifest_for_delta(archive: Path, context: dict, plan: dict) -> dict:
    """Build a schema-2 delta chunk manifest over non-contiguous archive spans."""
    if plan['archive_bytes']!=context['archive_bytes']:
        raise RemoteLocalImageError('local_images_archive_changed')
    sparse_whole=hashlib.sha256();chunks=[];offset=0
    cur_hash=hashlib.sha256();cur_len=0
    with archive.open('rb') as source:
        for span_off,span_len in plan['source_ranges']:
            source.seek(span_off)
            remaining=span_len
            while remaining>0:
                take=min(CHUNK_BYTES-cur_len,remaining,1<<20)
                data=source.read(take)
                if not data:raise RemoteLocalImageError('local_images_archive_changed')
                sparse_whole.update(data);cur_hash.update(data)
                cur_len+=len(data);remaining-=len(data)
                if cur_len==CHUNK_BYTES:
                    chunks.append({'index':len(chunks),'offset':offset,'bytes':cur_len,'sha256':'sha256:'+cur_hash.hexdigest()})
                    offset+=cur_len;cur_hash=hashlib.sha256();cur_len=0
        if cur_len>0:
            chunks.append({'index':len(chunks),'offset':offset,'bytes':cur_len,'sha256':'sha256:'+cur_hash.hexdigest()})
            offset+=cur_len
    if offset!=plan['sparse_bytes'] or len(chunks)>8192:
        raise RemoteLocalImageError('local_images_archive_changed')
    result={
        'schema':2,
        'context':context,
        'chunk_bytes':CHUNK_BYTES,
        'chunks':chunks,
        'assembly':{
            'schema':1,
            'sparse_bytes':plan['sparse_bytes'],
            'sparse_sha256':'sha256:'+sparse_whole.hexdigest(),
            'segments':plan['segments'],
        },
    }
    if len(json.dumps(result).encode())>2097151:
        raise RemoteLocalImageError('local_images_delta_protocol_unsupported','delta assembly manifest exceeds 2 MiB limit',failure={'phase':'coordinator_setup','values':{'cause':'delta_manifest_too_large','segments':len(plan['segments'])},'effects':{'cache':'unchanged','load':'not_started','reservation':'retained'}})
    return result


class Session:
    def __init__(self,argv,manifest,streams,timeout,cancelled):
        self.argv=argv;self.manifest=manifest;self.streams=streams;self.timeout=timeout;self.cancelled=cancelled
        self.finalizing=False;self.process=None;self.timer=None;self.pending=b'';self.deadline=time.monotonic()+timeout
    def channel_failure(self,cause):
        return RemoteLocalImageError('local_images_coordinator_channel_lost',failure={'phase':'finalize' if self.finalizing else 'coordinator_setup','values':{'cause':cause,'exit_code':self.process.poll() if self.process else None},'effects':{'cache':'unknown','load':'unknown' if self.finalizing else 'not_started','reservation':'unknown'}})
    def protocol_failure(self,cause,actual=None):
        from sandbox.remote_runtime.protocol import CONTROL_PROTOCOL_SPOKEN
        return RemoteLocalImageError('local_images_chunk_protocol_unsupported',failure={'phase':'coordinator_setup','values':{'cause':cause,'expected_schema':self.manifest['schema'],'expected_state':'chunk-session','expected_control_protocol':CONTROL_PROTOCOL_SPOKEN,'actual_schema':actual.get('schema') if isinstance(actual,dict) and type(actual.get('schema')) is int else None},'effects':{'cache':'unknown','load':'unknown','reservation':'unknown'}})
    def read(self):
        assert self.process is not None
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout,selectors.EVENT_READ)
            while b'\n' not in self.pending:
                if time.monotonic()>=self.deadline or (self.cancelled and self.cancelled()):
                    raise self.channel_failure('observation_interrupted')
                if not selector.select(min(.1,max(.001,self.deadline-time.monotonic()))):continue
                data=os.read(self.process.stdout.fileno(),65536)
                if not data:raise self.channel_failure('coordinator_channel_closed')
                self.pending+=data
                if len(self.pending)>1048576:raise self.protocol_failure('oversized_frame')
        raw,self.pending=self.pending.split(b'\n',1)
        try:value=local_images._json_loads_closed(raw)
        except (ValueError,UnicodeError):raise self.protocol_failure('invalid_json_frame') from None
        detail=worker_failure(value)
        if detail:raise RemoteLocalImageError('local_images_'+value['code'],failure=detail)
        return value
    def __enter__(self):
        try:
            try:self.process=subprocess.Popen(self.argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            except OSError as error:
                raise RemoteLocalImageError('local_images_coordinator_start_failed',failure={'phase':'coordinator_setup','values':{'errno':error.errno},'effects':{'cache':'unchanged','load':'not_started','reservation':'unknown'}}) from None
            self.timer=threading.Timer(self.timeout,self.process.kill);self.timer.start()
            self.process.stdin.write(json.dumps(self.manifest,sort_keys=True,separators=(',',':')).encode()+b'\n');self.process.stdin.flush()
            try:
                value=self.read()
            except RemoteLocalImageError as err:
                if self.manifest['schema']==2 and err.code=='local_images_chunk_manifest_invalid':
                    res_state=((err.failure or {}).get('effects') or {}).get('reservation','unknown')
                    raise RemoteLocalImageError('local_images_delta_protocol_unsupported',failure={'phase':'coordinator_setup','values':(err.failure or {}).get('values',{}),'effects':{'cache':'unchanged','load':'not_started','reservation':res_state}}) from None
                raise
            mid=local_images.canonical_digest(self.manifest)[7:]
            expected_schema=self.manifest['schema']
            if (not isinstance(value,dict) or set(value)!={'schema','state','manifest_id','token','streams','inventory'}
                    or type(value['schema']) is not int or value['schema']!=expected_schema or value['state']!='chunk-session'
                    or value['manifest_id']!=mid or not isinstance(value['token'],str) or not re.fullmatch(r'[a-f0-9]{32}',value['token'])
                    or type(value['streams']) is not int or value['streams']!=self.streams
                    or not isinstance(value['inventory'],list) or any(type(i) is not int or not 0<=i<len(self.manifest['chunks']) for i in value['inventory'])
                    or len(set(value['inventory']))!=len(value['inventory'])):
                if expected_schema==2 and isinstance(value,dict) and value.get('schema')==1:
                    raise RemoteLocalImageError('local_images_delta_protocol_unsupported',failure={'phase':'coordinator_setup','values':{'actual_schema':1},'effects':{'cache':'unchanged','load':'not_started','reservation':'unknown'}})
                raise self.protocol_failure('handshake_incompatible',value)
            self.ready=value;return self
        except BaseException:
            try:self.stop()
            except Exception:pass
            raise
    def stop(self):
        if self.timer:self.timer.cancel()
        if self.process:
            try:self.process.stdin.close()
            except (BrokenPipeError,OSError):pass
            try:self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill();self.process.wait(timeout=5)
            self.process.stdout.close()
    def __exit__(self,kind,*_args):
        try:self.stop()
        except Exception:
            if kind is None:raise self.channel_failure('coordinator_stop_unverified') from None
        return False
    def finalize(self):
        self.finalizing=True
        try:
            self.process.stdin.write(json.dumps({'schema':1,'action':'finalize','manifest_id':self.ready['manifest_id']}).encode()+b'\n');self.process.stdin.flush()
        except (BrokenPipeError,OSError):raise self.channel_failure('coordinator_write_failed') from None
        value=self.read()
        expected={'schema':1,'state':'loaded','bytes':self.manifest['context']['archive_bytes']}
        if value!=expected:raise self.channel_failure('load_ack_unverified')
        return value


def _load_chunks(entry,archive,context,reservation,*,timeout,streams,progress=None,cancelled=None,on_started=None,delta_plan:dict|None=None):
    if type(streams) is not int or not 1<=streams<=8:raise RemoteLocalImageError('local_images_upload_streams_invalid','--upload-streams must be 1–8; default 8, serial fallback 1.')
    started=time.monotonic();deadline=started+timeout
    manifest=manifest_for_delta(archive,context,delta_plan) if delta_plan is not None else manifest_for(archive,context)
    def budget():
        left=deadline-time.monotonic()
        if left<=0:raise RemoteLocalImageError('local_images_transfer_unknown')
        return left
    root=transport._local_image_root(entry)
    args=['python3','-c',PROGRAM,'coordinate',root,reservation,str(max(1,int(budget()))),str(streams)]
    cancelled_all=threading.Event();lock=threading.Lock();sent={};completed=set();last_report=0.;active=0
    def stopped():return cancelled_all.is_set() or bool(cancelled and cancelled())
    with Session(_remote.ssh_command_args(entry,shlex.join(args),multiplex=False),manifest,streams,budget(),cancelled) as session:
        if on_started:on_started()
        retained=set(session.ready['inventory']);completed.update(retained)
        retained_bytes=sum(manifest['chunks'][i]['bytes'] for i in retained)
        def report(force=False):
            nonlocal last_report
            now=time.monotonic()
            if progress and (force or now-last_report>=1):
                elapsed=max(now-started,.001);wire=sum(sent.values())
                progress(f'upload streams {streams} active {active}; chunks {len(completed)}/{len(manifest["chunks"])}; retained {retained_bytes} bytes; sent {wire} bytes; {wire/1_000_000/elapsed:.2f} MB/s aggregate')
                last_report=now
        with lock:report(True)
        first_error=None
        def send(item):
            nonlocal active, first_error, retained_bytes
            if stopped(): raise RemoteLocalImageError("local_images_transfer_unknown", "Chunk scheduling cancelled; no retry was started.")
            index=item['index'];expected={'schema':3,'state':'chunk-verified','manifest_id':session.ready['manifest_id'],'index':index,'bytes':item['bytes'],'sha256':item['sha256']}
            ready={**expected,'state':'chunk-ready'}
            argv=['python3','-c',PROGRAM,'put',root,reservation,str(max(1,min(180,int(budget())))),session.ready['manifest_id'],session.ready['token'],str(index)]
            def update(count):
                with lock:sent[index]=count;report()
            with lock:active+=1
            try:
                with connections.channel(shlex.join(argv)) as command:
                    if delta_plan is not None:
                        slices=blob_delta.chunk_source_ranges(delta_plan['source_ranges'],item['offset'],item['bytes'])
                        result=local_images.stream_archive(command,archive,
                            timeout=min(180,budget()),cancelled=stopped,ready_frame=ready,complete_frame=expected,
                            source_ranges=slices,range_bytes=item['bytes'],on_progress=update)
                    else:
                        result=local_images.stream_archive(command,archive,
                            timeout=min(180,budget()),cancelled=stopped,ready_frame=ready,complete_frame=expected,
                            range_start=item['offset'],range_bytes=item['bytes'],on_progress=update)
                try:value=local_images._json_loads_closed(result['output_tail'].splitlines()[-1])
                except (ValueError,IndexError,UnicodeError):value=None
                detail=worker_failure(value)
                if detail:raise RemoteLocalImageError('local_images_'+value['code'],failure=detail)
                if (result['returncode']!=0 or result['timed_out'] or result['cancelled'] or result['broken_pipe'] or value!=expected
                        or (not result.get('already_present') and result['sha256']!=item['sha256'])):
                    raise RemoteLocalImageError('local_images_chunk_transfer_failed',failure={'phase':'chunk_receive','values':{'index':index,'exit_code':result['returncode'],'timed_out':result['timed_out'],'cancelled':result['cancelled'],'sent_bytes':result['sent_bytes'],'cause':('master_or_connection_lost' if result['returncode']==255 else 'transfer_interrupted' if result['timed_out'] or result['cancelled'] else 'chunk_ack_unverified')},'effects':{'cache':'partial_may_exist','load':'not_started','reservation':'unknown'}})
                with lock:
                    if result.get('already_present') and index not in completed:retained_bytes+=item['bytes']
                    completed.add(index);report(True)
            except Exception as error:
                with lock:
                    if first_error is None: first_error=error
                cancelled_all.set()
                raise
            finally:
                with lock:active-=1
        if progress:progress(f'upload streams {streams}; authenticating reusable channels serially (maximum 1 unauthenticated); no chunk retries')
        pending_items=iter(item for item in manifest['chunks'] if item['index'] not in retained)
        with UploadConnections(entry,streams,budget,stopped) as connections, ThreadPoolExecutor(max_workers=streams) as pool:
            outstanding=set()
            def submit():
                if stopped(): return
                item=next(pending_items,None)
                if item is not None:outstanding.add(pool.submit(send,item))
            for _ in range(streams):submit()
            while outstanding:
                done,outstanding=wait(outstanding,return_when=FIRST_COMPLETED)
                for future in done:
                    try:future.result()
                    except Exception as error:
                        if first_error is None:first_error=error
                        cancelled_all.set()
                if first_error is None:
                    for _ in done:submit()
            if first_error:raise first_error
        if stopped():raise RemoteLocalImageError('local_images_transfer_unknown')
        if progress:progress(f'upload streams {streams}; chunks {len(completed)}/{len(manifest["chunks"])} verified; verifying whole bundle before Docker load')
        result=session.finalize()
        with lock:report(True)
        return {**result,'streams':streams,'chunk_count':len(manifest['chunks']),'uploaded_bytes':sum(sent.values()),
                'resumed_bytes':retained_bytes,'seconds':round(time.monotonic()-started,3),
                'transfer_mode':'delta' if delta_plan is not None and delta_plan['cached_blobs']>0 else 'full',
                'fallback_reason':None,
                'sparse_bytes':delta_plan['sparse_bytes'] if delta_plan is not None else context['archive_bytes'],
                'cached_blobs':delta_plan['cached_blobs'] if delta_plan is not None else 0,
                'cached_bytes':delta_plan['cached_bytes'] if delta_plan is not None else 0,
                'uploaded_blobs':delta_plan['upload_blobs'] if delta_plan is not None else 0,
                'delta_saved_bytes':delta_plan['cached_bytes'] if delta_plan is not None else 0}


def load_chunks(*args,**kwargs):
    try:return _load_chunks(*args,**kwargs)
    except RemoteLocalImageError as error:
        if error.failure and error.failure['effects'].get('reservation')=='retained':
            error.failure['effects']['reservation']='unknown'  # coordinator closes after the receiver refusal
        raise
    except ConnectionFailure as error:
        raise RemoteLocalImageError('local_images_ssh_setup_failed',failure={
            'phase':'ssh_setup','values':{'cause':error.cause,'attempts':error.attempts,'max_unauthenticated':1,'streams':kwargs['streams']},
            'effects':{'cache':'unchanged_or_retained','load':'not_started','reservation':'unknown'}}) from None

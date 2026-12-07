# Build context is the reviewed Sandbox source root. Only the authorized
# lifecycle builder chooses BASE_IMAGE, an explicitly pinned immutable image.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG BASE_IMAGE
ARG SOURCE_DIGEST
USER 0:0
WORKDIR /opt/sandbox
COPY sandbox/__init__.py /opt/sandbox/sandbox/__init__.py
COPY sandbox/hosting/__init__.py sandbox/hosting/names.py /opt/sandbox/sandbox/hosting/
COPY sandbox/hosting/baselines/__init__.py sandbox/hosting/baselines/models.py sandbox/hosting/baselines/worker.py sandbox/hosting/baselines/worker_entry.py /opt/sandbox/sandbox/hosting/baselines/
# No package manager or guessed image tags. These checks happen only during an
# explicitly authorized image build, never when a baseline request runs.
RUN /usr/bin/python3 -I -c 'import re,sys; assert sys.version_info >= (3,12); assert re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}",sys.argv[1]); assert re.fullmatch(r"[0-9a-f]{64}",sys.argv[2])' "$BASE_IMAGE" "$SOURCE_DIGEST"
RUN /usr/bin/timeout --version | /usr/bin/python3 -I -c 'import sys; assert "GNU coreutils" in sys.stdin.read()'
RUN /usr/bin/python3 -I -B -c 'import os,pathlib,sys; sys.path.insert(0,"/opt/sandbox"); from sandbox.hosting.baselines.worker_entry import WORKER_SOURCE_FILES,source_bundle_digest; root=pathlib.Path("/opt/sandbox"); actual=source_bundle_digest({p:(root/p).read_bytes() for p in WORKER_SOURCE_FILES}); assert actual == sys.argv[1]; marker=root/"worker-source.sha256"; fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o444); os.write(fd,(actual+"\n").encode("ascii")); os.fsync(fd); os.close(fd)' "$SOURCE_DIGEST"
RUN /usr/bin/python3 -I -c 'import os,pathlib; root=pathlib.Path("/opt/sandbox"); paths=[root,*root.rglob("*")]; [(os.chown(p,0,0),os.chmod(p,0o555 if p.is_dir() else 0o444)) for p in paths]; os.makedirs("/scope",mode=0o755,exist_ok=True); os.chown("/scope",0,0); os.chmod("/scope",0o755); [(os.makedirs("/scope/"+n,mode=0o700,exist_ok=True)) for n in ("database","wordpress","archive","scratch")]'
ENTRYPOINT ["/usr/bin/python3", "-I", "/opt/sandbox/sandbox/hosting/baselines/worker_entry.py"]
CMD []

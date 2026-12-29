# Dashboard events in Sandbox Desktop

Electron and Tauri build the dashboard Content Security Policy from hashes
of the delivered HTML. The dashboard can replace or patch its views after
that response. Rendered controls carry escaped values in `data-*`
attributes. Typed listeners on stable containers dispatch those values to
the existing dashboard actions.

Register listeners once during dashboard startup. Use the owning container
for regenerated controls and keep navigation, disabled controls, and
confirmation behavior in the existing paths. Sidebar menu clicks cancel
the enclosing row link and close the menu before running its action.
Custom select changes update the displayed label and modal value before
confirmation. WordPress preconnect uses captured focus and pointer-entry
events because those events do not bubble.

The hosted WordPress action uses the same one-time sign-in endpoint in
browsers and in Sandbox Desktop. A browser opens a progress tab from the
initial click. A desktop shell displays an **Open WordPress admin** link
after validating the response. The user activates the link to continue in
the system browser. The dialog holds the link only until it closes.

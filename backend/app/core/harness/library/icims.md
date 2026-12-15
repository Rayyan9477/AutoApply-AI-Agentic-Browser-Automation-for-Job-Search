## iCIMS recipe (browser-use 1.x)

- Career sites are `careers-<company>.icims.com` or `<company>.icims.com/jobs/<id>/job`. The application form runs inside an iframe (`#icims_content_iframe`) that can be cross-origin: `t = iframe_target('icims.com')`, then use `js(..., target_id=t)` and a flattened session (`cdp('Target.attachToTarget', targetId=t, flatten=True)['sessionId']`) for clicks and uploads.
- Flow: Apply now -> sign in or create a profile (email plus password) -> a multi-step form (contact, resume, questions, disclosures) -> review -> submit. Use the site-account tool before touching the login form and type the vaulted password only with `type_secret`.
- Pages are classic server-rendered forms: ids are verbose and may change, so find fields by label text through the AX tree or `label[for]`, and read each value back after typing.
- Resume: `cdp('DOM.setFileInputFiles', session_id=sid, files=[path], backendNodeId=n)` on the file input inside the frame, or `upload_file(n, path)` with the node id. Wait for the uploaded filename text.
- Each step has Next/Save buttons at the bottom of the frame; scroll them into view first. Validation messages appear above the form: read them after every Next because the page just reloads when a required field is empty.
- Sessions time out quickly; if the frame reloads to a login page, sign in again with the stored account instead of creating another.
- Confirmation text usually reads that the application was received. Without it, report the submission as unconfirmed.

## Ashby recipe (browser-use 1.x)

- Postings are `jobs.ashbyhq.com/<org>/<id>`; the form is the Application tab (`.../application`). Company sites may embed it in a cross-origin iframe whose url contains `ashbyhq.com`: use `iframe_target('ashbyhq.com')` and `js(..., target_id=t)`.
- The form is a single page of React inputs. System fields have names like `_systemfield_name`, `_systemfield_email`; custom questions use opaque uuid names, so locate inputs by their visible label through the AX tree (`role=textbox`, name equals the label) rather than by name.
- Fill with `cdp('DOM.focus', backendNodeId=n)` then `type_text(value)`; if the Submit button stays disabled use `fill_input`. Always read the value back.
- Resume: `upload_file('input[type=file]', path)`; Ashby shows the filename and may autofill name and email: re-read them. Yes/No questions are buttons or radio groups: click the label text and verify `aria-checked`.
- Location and school style fields are async comboboxes: type a prefix, wait for `[role=option]`, click it.
- Submit is the button labelled "Submit Application". A spam check can show a captcha; request human help instead of retrying.
- Confirmation: the page replaces the form with a thank-you message. Inline red error text under a field means nothing was sent.

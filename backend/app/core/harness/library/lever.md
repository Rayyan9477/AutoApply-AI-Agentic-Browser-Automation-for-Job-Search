## Lever recipe (browser-use 1.x)

- Postings are `jobs.lever.co/<company>/<id>`; the form is at `/apply`. Navigate straight to `.../apply` when the posting page only shows an Apply button.
- Inputs use `name` attributes: `input[name=name]` (full name in one field), `input[name=email]`, `input[name=phone]`, `input[name=org]` (current company), and links as `input[name="urls[LinkedIn]"]`, `input[name="urls[GitHub]"]`, `input[name="urls[Portfolio]"]`. Fill with `fill_input(selector, value)` if the plain insert leaves the Submit button disabled.
- Resume: `upload_file('input[name=resume]', path)` (the visible "Attach Resume/CV" button wraps it). Wait for the filename chip to appear; Lever may auto-fill fields from the parsed resume, so re-read every field afterwards and overwrite wrong values.
- Custom questions are cards: `input[name^="cards["]`, `textarea[name^="cards["]`, and radio or select groups inside `.application-question`. Required ones carry a `*` in the label.
- The submit button is `#btn-submit` (text "Submit application"). Lever commonly shows an hCaptcha under the form (`.h-captcha`, iframe url contains `hcaptcha`): if it renders a challenge, request human help for captcha instead of retrying.
- Confirmation: url ends with `/thanks` or the page shows a thank-you message. If the form is still present with inline errors, nothing was submitted.

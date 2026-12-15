## Greenhouse recipe (browser-use 1.x)

- Hosted boards live on `boards.greenhouse.io/<company>/jobs/<id>` or `job-boards.greenhouse.io/<company>/jobs/<id>`. Company career pages often embed the form in a cross-origin iframe (`#grnhse_iframe`, url contains `greenhouse.io/embed/job_app`): `t = iframe_target('greenhouse.io/embed')` and run every `js(..., target_id=t)` there. Alternatively open the iframe's own url in the tab: it is the same form without the wrapper.
- Core inputs have stable ids: `#first_name`, `#last_name`, `#email`, `#phone`. The newer job-boards form is React: after `type_text`, confirm with a read-back and press Tab so validation runs.
- Resume: the visible control is an "Attach" button; the real input is `input[type=file]` inside the resume field (`#resume`, or `[data-field=resume]`). Use `upload_file('#resume', path)` first; if no element matches, query `input[type=file]` and use the first. Cover letter has its own file input; skip it unless the task provides one.
- Custom questions are `#question_<number>` (text), `select` elements, or react-select comboboxes (`role=combobox` input with `.select__option` choices): click, type a prefix, wait for `[role=option]`, click the matching option, and read the selected label back.
- Location fields use an async autocomplete: type a city prefix, wait for the list, pick the option; free text alone does not validate.
- Self-identification questions (gender, race, veteran, disability) are optional selects at the bottom: use the answer sheet or the decline option.
- Submit is `button[type=submit]` labelled "Submit application" (older boards use `#submit_app`). An invisible reCAPTCHA may challenge on submit: if a challenge image appears, request human help, never guess.
- Confirmation: the url gains `/confirmation` or the page says "Thank you for applying". A form that reloads with red `.field-error` text did not submit.

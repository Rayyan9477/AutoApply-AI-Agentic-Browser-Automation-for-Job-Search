## SmartRecruiters recipe (browser-use 1.x)

- Postings are `jobs.smartrecruiters.com/<company>/<id>-<slug>`; Apply opens `.../apply` or an overlay. Some company sites embed the flow in a cross-origin iframe: `iframe_target('smartrecruiters.com')`.
- The form is built from web components with SHADOW DOM, so `document.querySelector` returns nothing for inner inputs. Discover fields through the accessibility tree (`Accessibility.getFullAXTree`, role `textbox` or `combobox`, with backendDOMNodeId), then `cdp('DOM.focus', backendNodeId=n)` and `type_text(value)`. The AX tree sees shadow roots; selectors do not.
- Resume: `upload_file(n, path)` with the backendNodeId of the file input (a node id reaches into shadow roots; a CSS selector does not). Wait for the filename to render, then re-read the autofilled personal fields.
- Location, school and phone-country controls are async comboboxes: focus, type a prefix, wait for options in the AX tree, click the option by `DOM.getBoxModel` coordinates.
- Radio and checkbox questions: click the visible label, then verify the checked state through the AX node's `checked` property.
- Submit is the button labelled "Submit". Hidden consent checkboxes (privacy policy) must be ticked or Submit stays disabled; read the AX tree for unchecked required boxes before clicking.
- Confirmation: a thank-you panel appears and the url changes; otherwise treat the submit as unconfirmed.

# Read for Agent store candidate

This checklist applies to `npm run package:store`. Submit the store ZIP only. The desktop companion and the manual conversation edition have different permissions.

## Listing draft

**Save what you read to Raw Memory on your Mac.** After you consent and grant website access, the extension records reading progress, highlights and page text. Optional settings cover feed activity, links between pages and retrieval by assistants you authorize. Pause a site or turn off collection and clear pending items. Previously delivered records can be managed in Raw Memory. A compatible desktop service is required.

## Permission explanations

| Manifest entry | Reviewer explanation |
| --- | --- |
| storage | Keep settings, consent and unsent records locally so a failed delivery can be retried. |
| scripting | Register the bundled reader after consent and remove it on withdrawal. |
| idle | Avoid counting time away from the computer as reading time. |
| alarms | Retry queued local deliveries when the receiver becomes available. |
| contextMenus | Allow a user to save selected text with the page source. |
| Loopback host access | Contact the local service on 127.0.0.1 ports 8765 and 8741. |
| Optional HTTP and HTTPS site access | Read pages chosen under the consent settings. No access to private browsing. |

## Privacy checks before submission

- Compare the final listing, the built manifest, onboarding and the [public policy](https://rawmemory.app/privacy). Identify the desktop and store editions by name. For the store edition state explicitly that capture starts off. Feed observation, page links and assistant access are separate choices.
- Disclose page addresses, titles, text, selections, reading and interaction data, the local retry queue, retention after delivery and how users withdraw records. Explain that a connected assistant may send permitted excerpts to its own provider. Check actual data categories in each store portal against the current build.
- Confirm the exact package contains no desktop pairing, form fill, AI history import, remotely hosted code or static content scripts. Check fresh installation, denial, grant, revocation and reconnect in an isolated profile under the [review procedure](README.md#store-review-build).
- Verify the ZIP against its SHA-256 sidecar. Test its extracted contents with `python3 scripts/smoke_browser_popup.py PATH_TO_EXTRACTED_ZIP`. Set `RAW_MEMORY_TEST_CHROMIUM` to a compatible Chrome for Testing executable when needed. The toolbar smoke test checks pre-consent registration and delivery. It cannot prove successful post-consent capture.
- Supply the icon and [screenshots of the actual extension](https://developer.chrome.com/docs/webstore/images). Keep browsing data out of screenshots. Record the package digest, portal decisions and store-specific IDs independently for Chrome and Edge. Enable storefront links only after a fresh profile can install from a verified public listing.

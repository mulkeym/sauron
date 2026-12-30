# Browser libraries

Vendored browser builds, so the control panel works on a network without internet access. `tests/test_admin/test_no_outside_hosts.py` fails if a page loads something from another host, or if a file here doesn't match its SHA-256 below.

Playground answers:

- `marked.umd.js`: marked 18.0.13, SHA-256 `b147274a9ce27d17276587167e49483d719f6893eeca3a3667a59797661d3556`
- `MARKED-LICENSE`: marked 18.0.13, SHA-256 `8e3a3f82f59a60958f56ca08f445647c32a4733dc7ca6c2c46f6eb898471ab9c`
- `purify.min.js`: dompurify 3.4.15, SHA-256 `f263b05369e050fa175d4ecb9c9358eb4253602d510297adfb31df48b2f1c4d5`
- `DOMPURIFY-LICENSE`: dompurify 3.4.15, SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`

Buttons and forms on every page:

- `htmx.min.js`: htmx.org 1.9.12, SHA-256 `449317ade7881e949510db614991e195c3a099c4c791c24dacec55f9f4a2a452`
- `HTMX-LICENSE`: htmx.org 1.9.12, SHA-256 `d3d2456f76414f2456104660ebd65aff1c04cd7966b942bdabd63f3cdb316a38`

Knowledge graph, "Cosmos (GPU)" view:

- `cosmos-graph.min.js`: @cosmos.gl/graph 3.0.0-beta.9 (`dist/index.min.js`), SHA-256 `c7eb430331a177a5d72de792ecc826fc53b5b48f2689e138c04b567a6eea73c9`
- `COSMOS-GRAPH-LICENSE`: @cosmos.gl/graph 3.0.0-beta.9, SHA-256 `b26731c49be8775660663bf06987b38e0432519586dd577115c66ce3e17dedcf`
- `COSMOS-GRAPH-BUNDLED-LICENSES`: the 27 libraries packed inside it, SHA-256 `31ac48d90664ac257b413de373ab3f1d18e86287d298339ac3ff9f1fcd55a460`

Knowledge graph, "3D Force Graph" view:

- `3d-force-graph.min.js`: 3d-force-graph 1.80.3, SHA-256 `fd64043e151d161e2d88dcd6caeddabf55a314ee8b98f64f0db5d9d02596f634`
- `3D-FORCE-GRAPH-LICENSE`: 3d-force-graph 1.80.3, SHA-256 `7262e566e874d1ce8cfadace01d4f635f8d704b6bdf7b4345cc028e5faeafded`
- `3D-FORCE-GRAPH-BUNDLED-LICENSES`: the 31 libraries packed inside it, SHA-256 `6382e63b08c3a8779d97ecdaff278291f312237e290e9124d93da2fb440f18cb`

Sources: https://github.com/markedjs/marked, https://github.com/cure53/DOMPurify, https://github.com/bigskysoftware/htmx, https://github.com/cosmosgl/graph and https://github.com/vasturiano/3d-force-graph. Downloaded from their versioned npm packages; package SHA-512 integrity verified. Licenses are included. The two lists of bundled licenses were put together from the source maps in the packages, the libraries' lock files, and each library's own license file.

What a security scan may report about `cosmos-graph.min.js`:

- It names two addresses on `cdn.jsdelivr.net` and `unpkg.com`. They belong to debugging tools of luma.gl, which load only if someone switches on luma.gl's debug settings in their own browser. Sauron never does.
- It contains its own DOMPurify 3.3.3, which has published security advisories. Cosmos uses it only for its `attribution` text, which Sauron leaves empty.

To update, select reviewed versions, verify package integrity, replace the browser builds and licenses, update the checksums above, and run the browser tests (`test_playground_markdown_browser.py` and `test_pages_without_internet_browser.py`).

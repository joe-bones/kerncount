Shared contract fixtures for the in-app updater (spec "Contracts" + "Contract amendments").

Read by BOTH test suites, so the Go launcher and the Python GUI cannot drift apart silently:
- pytest: tests/test_update_contract.py
- go test: launcher/contract_test.go

`health.json` (started.json + /api/health) is run by tests/test_gui_update.py and launcher/health_contract_test.go.

Change a file here only together with both implementations.

`release.json` covers `files.<kind>.size` (bytes, optional for manifests written before it existed; `null` = absent;
otherwise an integer 0..2^53-1). Only `wheel` and `lock-*` entries are checked; unknown kinds are ignored whole.
Clients read at most `size` bytes of a file (exactly `size`, else the download fails); without `size` at most 1 GiB;
`latest.json` itself at most 1 MB, requested with `Cache-Control: no-cache`.

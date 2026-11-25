The original Salesflo detail capture has not been supplied in this repository.

Place the original attachment at `salesflo_invoice_details.html` in this directory
to enable `test_actual_capture_when_supplied`. The file is ignored by Git because
it contains business data. Do not use reconstructed HTML as a production capture.

Clearly labeled synthetic demo fixtures are packaged separately at
`src/salesflo_qb/fixtures/`. Synthetic tests verify implementation behavior, not
compatibility with the unprovided original capture or live Salesflo account.

# A single InvoiceAdd attempt. Never retries ProcessRequest after a write.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$processor = $null
$ticket = $null
$connected = $false
$writeStarted = $false
$stage = 'validation'
$output = $null
try {
    $packet = [Console]::In.ReadToEnd() | ConvertFrom-Json
    [xml]$add = $packet.invoice_add
    $nodes = @($add.QBXML.QBXMLMsgsRq.ChildNodes)
    if ($nodes.Count -ne 1 -or $nodes[0].Name -ne 'InvoiceAddRq') { throw 'Only one InvoiceAdd is allowed' }
    $invoice = $nodes[0].SelectSingleNode('InvoiceAdd')
    if ($null -eq $invoice -or $invoice.CustomerRef.ListID -ne $packet.customer_id -or
        $invoice.Memo -ne $packet.memo -or $invoice.Other -ne $packet.invoice_number) { throw 'Packet mismatch' }
    $culture = [Globalization.CultureInfo]::InvariantCulture
    $expected = [decimal]::Parse($packet.expected_total, $culture)
    $sum = [decimal]0
    foreach ($line in $invoice.SelectNodes('InvoiceLineAdd')) {
        $sum += [decimal]::Parse($line.Amount, $culture)
    }
    if ($sum -ne $expected) { throw 'Packet total mismatch' }
    $stage = 'COM activation'
    $processor = New-Object -ComObject QBXMLRP2.RequestProcessor
    $stage = 'OpenConnection2'
    $processor.OpenConnection2('', 'Salesflo QuickBooks Invoice Importer', 1)
    $connected = $true
    $stage = 'BeginSession'
    # This separate application needs write authorization. The inspector stays read-only.
    $ticket = $processor.BeginSession('', 2)
    $stage = 'company verification'
    $companyFile = $processor.GetCurrentCompanyFileName($ticket)
    if ([IO.Path]::GetFullPath($companyFile) -ine [IO.Path]::GetFullPath($packet.company_file)) { throw 'Wrong company file' }
    $stage = 'preferences verification'
    $preferencesRaw = $processor.ProcessRequest($ticket, '<?xml version="1.0"?><?qbxml version="6.0"?><QBXML><QBXMLMsgsRq onError="stopOnError"><PreferencesQueryRq/></QBXMLMsgsRq></QBXML>')
    [xml]$preferences = $preferencesRaw
    $preferenceResponse = $preferences.SelectSingleNode('/QBXML/QBXMLMsgsRs/PreferencesQueryRs')
    if ($null -eq $preferenceResponse -or $preferenceResponse.statusCode -ne '0' -or
        $null -eq $preferenceResponse.SelectSingleNode('PreferencesRet') -or
        $null -ne $preferenceResponse.SelectSingleNode('PreferencesRet/SalesTaxPreferences')) {
        throw 'Unsupported preferences; this first test requires sales tax disabled'
    }
    $stage = 'duplicate query'
    [xml]$query = $packet.invoice_query
    $queryNodes = @($query.QBXML.QBXMLMsgsRq.ChildNodes)
    if ($queryNodes.Count -ne 1 -or $queryNodes[0].Name -ne 'InvoiceQueryRq') { throw 'Invalid duplicate query' }
    $pages = New-Object 'System.Collections.Generic.List[string]'
    $duplicate = $false
    $pageCount = 0
    do {
        if (++$pageCount -gt 1000) { throw 'Duplicate query limit exceeded' }
        $raw = $processor.ProcessRequest($ticket, $query.OuterXml)
        [xml]$document = $raw
        $response = $document.SelectSingleNode('/QBXML/QBXMLMsgsRs/InvoiceQueryRs')
        if ($null -eq $response -or $response.statusCode -notin @('0','1')) { throw 'Duplicate query failed' }
        $pages.Add($raw)
        foreach ($existing in $response.SelectNodes('InvoiceRet')) {
            $sourceMarker = $packet.memo.Split('|')[0]
            if (($existing.Memo -and $existing.Memo.Contains($sourceMarker)) -or
                $existing.Other -eq $packet.invoice_number -or $existing.RefNumber -eq $packet.invoice_number) {
                $duplicate = $true
            }
            foreach ($member in $packet.members) {
                if (($existing.Memo -and $existing.Memo.Contains($member.marker)) -or
                    $existing.Other -eq $member.number -or $existing.RefNumber -eq $member.number) {
                    $duplicate = $true
                }
            }
            $anotherSource = $false
            if ($existing.Memo -match '^Salesflo:([0-9a-f]{64})(\||$)') {
                $anotherSource = ('Salesflo:' + $Matches[1]) -ne $sourceMarker
            }
            if (-not $anotherSource -and $existing.CustomerRef.ListID -eq $packet.customer_id) {
                $total = [decimal]::Parse($existing.Subtotal, $culture) + [decimal]::Parse($existing.SalesTaxTotal, $culture)
                if ([Math]::Abs($total - $expected) -le [decimal]0.01) { $duplicate = $true }
            }
        }
        $remaining = 0
        if ($response.HasAttribute('iteratorRemainingCount')) { $remaining = [int]$response.iteratorRemainingCount }
        if ($remaining -lt 0) { throw 'Invalid pagination' }
        if ($remaining -gt 0) {
            if (-not $response.iteratorID) { throw 'Missing iterator' }
            $queryNodes[0].SetAttribute('iterator','Continue')
            $queryNodes[0].SetAttribute('iteratorID',[string]$response.iteratorID)
        }
    } while ($remaining -gt 0)
    if ($duplicate) {
        $output = @{ result='duplicate'; invoice_pages=@($pages.ToArray()); write_started=$false }
    } else {
        $stage = 'InvoiceAdd'
        # A flushed event lets Python distinguish an authorization timeout from
        # an uncertain write. This must complete before ProcessRequest starts.
        [Console]::Out.WriteLine('{"event":"invoice_add_start"}')
        [Console]::Out.Flush()
        $writeStarted = $true
        $raw = $processor.ProcessRequest($ticket, $add.OuterXml)
        $output = @{ result='response'; response=$raw; write_started=$true; company_file=$companyFile }
    }
} catch {
    $output = @{ result='error'; stage=$stage; hresult=$_.Exception.HResult.ToString('X8'); write_started=$writeStarted }
} finally {
    # A confirmed response must survive cleanup errors; never hide a created TxnID.
    if ($null -ne $ticket) { try { $processor.EndSession($ticket) } catch {} }
    if ($connected) { try { $processor.CloseConnection() } catch {} }
    if ($null -ne $processor) { $null = [Runtime.InteropServices.Marshal]::FinalReleaseComObject($processor) }
}
$output | ConvertTo-Json -Depth 8 -Compress

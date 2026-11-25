$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$processor = $null
$ticket = $null
$connected = $false
$failed = $false
$stage = 'request validation'
$failureCode = $null
try {
    # The request processor and its preferences share COM identity. Explicitly
    # select IAuthPreferences so .NET does not bind to the processor's IDispatch.
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
[ComImport, Guid("4277578A-9687-4EBC-8586-1CA4759B17C3"), InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
public interface IReadOnlyPreferences {
    void PutIsReadOnly([MarshalAs(UnmanagedType.VariantBool)] bool value);
}
public static class QuickBooksReadOnly {
    public static void Set(object preferences) {
        ((IReadOnlyPreferences)preferences).PutIsReadOnly(true);
    }
}
"@
    $requests = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $kinds = @('Company', 'Customer', 'Item')
    foreach ($optional in @('Invoice', 'Preferences')) {
        if ($requests.PSObject.Properties.Name -contains $optional) { $kinds += $optional }
    }
    # Validate the entire request set before opening a QuickBooks session.
    foreach ($kind in $kinds) {
        [xml]$document = $requests.$kind
        $nodes = @($document.QBXML.QBXMLMsgsRq.ChildNodes)
        if ($nodes.Count -ne 1 -or $nodes[0].Name -ne ($kind + 'QueryRq')) {
            throw 'Only read-only queries are allowed'
        }
    }
    $stage = 'COM activation'
    $processor = New-Object -ComObject QBXMLRP2.RequestProcessor
    $stage = 'OpenConnection2'
    $processor.OpenConnection2('', 'Salesflo QuickBooks Read Only Inspector', 1)
    $connected = $true
    $stage = 'read-only authorization preferences'
    [QuickBooksReadOnly]::Set($processor.AuthPreferences)
    $stage = 'BeginSession'
    $ticket = $processor.BeginSession('', 2)
    $stage = 'company identity and supported versions'
    $companyFile = $processor.GetCurrentCompanyFileName($ticket)
    $versions = @($processor.QBXMLVersionsForSession($ticket))
    if ($versions -notcontains '6.0') { throw 'qbXML 6.0 is required' }
    $responses = @{}
    foreach ($kind in $kinds) {
        $stage = $kind + ' query'
        [xml]$document = $requests.$kind
        $pages = New-Object 'System.Collections.Generic.List[string]'
        $pageCount = 0
        do {
            $pageCount++
            if ($pageCount -gt 1000) { throw 'Query pagination limit exceeded' }
            $raw = $processor.ProcessRequest($ticket, $document.OuterXml)
            [xml]$responseDocument = $raw
            $response = $responseDocument.SelectSingleNode('/QBXML/QBXMLMsgsRs/' + $kind + 'QueryRs')
            if ($null -eq $response) { throw 'Missing query response' }
            if ($response.GetAttribute('statusCode') -notin @('0', '1')) { throw 'Query failed' }
            $pages.Add($raw)
            $remainingText = $response.GetAttribute('iteratorRemainingCount')
            $remaining = 0
            if ($remainingText) { $remaining = [int]$remainingText }
            if ($remaining -lt 0) { throw 'Invalid query pagination' }
            if ($remaining -gt 0) {
                $iteratorId = $response.GetAttribute('iteratorID')
                if (-not $iteratorId) { throw 'Missing iterator ID' }
                $query = $document.SelectSingleNode('/QBXML/QBXMLMsgsRq/' + $kind + 'QueryRq')
                $query.SetAttribute('iterator', 'Continue')
                $query.SetAttribute('iteratorID', $iteratorId)
                # Continuation retains only the page size; initial filters live in the iterator.
                foreach ($child in @($query.ChildNodes)) {
                    if ($child.Name -notin @('MaxReturned', 'IncludeLineItems')) { $null = $query.RemoveChild($child) }
                }
            }
        } while ($remaining -gt 0)
        $responses[$kind] = @($pages.ToArray())
    }
    $output = @{ company_file = $companyFile; versions = $versions; responses = $responses }
} catch {
    $failed = $true
    $failureCode = $_.Exception.HResult.ToString('X8')
} finally {
    if ($null -ne $ticket) {
        try { $processor.EndSession($ticket) } catch { $failed = $true }
    }
    if ($connected) {
        try { $processor.CloseConnection() } catch { $failed = $true }
    }
    if ($null -ne $processor) { $null = [Runtime.InteropServices.Marshal]::FinalReleaseComObject($processor) }
}
if ($failed) {
    @{ stage = $stage; hresult = $failureCode } | ConvertTo-Json -Compress
    exit 2
}
$output | ConvertTo-Json -Depth 8 -Compress

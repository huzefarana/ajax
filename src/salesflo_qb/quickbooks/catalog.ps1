# Query an exact stable name before one create-only request. Never send Mod.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$processor = $null
$ticket = $null
$connected = $false
try {
    $packet = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($packet.kind -notin @('CustomerAdd', 'ItemInventoryAdd')) { throw 'Unsupported add' }
    [xml]$add = $packet.add
    $nodes = @($add.QBXML.QBXMLMsgsRq.ChildNodes)
    if ($nodes.Count -ne 1 -or $nodes[0].Name -ne ($packet.kind + 'Rq')) { throw 'Unsupported request' }
    $body = $nodes[0].SelectSingleNode($packet.kind)
    if ($null -eq $body -or $body.Name -ne $packet.name) { throw 'Name mismatch' }
    $processor = New-Object -ComObject QBXMLRP2.RequestProcessor
    $processor.OpenConnection2('', 'Salesflo QuickBooks Catalog Creator', 1)
    $connected = $true
    $ticket = $processor.BeginSession('', 2)
    $companyFile = $processor.GetCurrentCompanyFileName($ticket)
    if ([IO.Path]::GetFullPath($companyFile) -ine [IO.Path]::GetFullPath($packet.company_file)) { throw 'Wrong company' }
    if (@($processor.QBXMLVersionsForSession($ticket)) -notcontains '6.0') { throw 'Unsupported version' }
    $kind = if ($packet.kind -eq 'CustomerAdd') { 'Customer' } else { 'ItemInventory' }
    $queryKind = if ($kind -eq 'Customer') { 'Customer' } else { 'Item' }
    $escaped = [Security.SecurityElement]::Escape($packet.name)
    $query = '<?xml version="1.0"?><?qbxml version="6.0"?><QBXML><QBXMLMsgsRq onError="stopOnError"><' + $queryKind + 'QueryRq><ActiveStatus>All</ActiveStatus><NameFilter><MatchCriterion>Equal</MatchCriterion><Name>' + $escaped + '</Name></NameFilter></' + $queryKind + 'QueryRq></QBXMLMsgsRq></QBXML>'
    $raw = $processor.ProcessRequest($ticket, $query)
    [xml]$response = $raw
    $rs = $response.SelectSingleNode('/QBXML/QBXMLMsgsRs/' + $queryKind + 'QueryRs')
    if ($null -eq $rs -or $rs.statusCode -notin @('0', '1')) { throw 'Query failed' }
    $records = @($rs.ChildNodes)
    if ($records.Count -gt 0) {
        if ($records.Count -ne 1 -or $records[0].LocalName -ne ($kind + 'Ret')) { throw 'Existing name conflict; match manually' }
        $record = $records[0]
        if ($record.IsActive -ne 'true') { throw 'Inactive record; match manually' }
        # A successful prior add can be recovered after a timeout or lost local save.
        # Exact field checks prevent adopting unrelated records with the same name.
        foreach ($field in $body.ChildNodes) {
            if ($field.LocalName -in @('Name', 'IsActive')) { continue }
            $existing = $record.SelectSingleNode($field.LocalName)
            if ($null -eq $existing) { throw 'Existing record differs; match manually' }
            if ($field.HasChildNodes -and $field.FirstChild.NodeType -eq [Xml.XmlNodeType]::Element) {
                foreach ($ref in $field.ChildNodes) {
                    if ($existing.SelectSingleNode($ref.LocalName).InnerText -cne $ref.InnerText) { throw 'Existing account differs' }
                }
            } elseif ($field.LocalName -in @('SalesPrice', 'PurchaseCost')) {
                $culture = [Globalization.CultureInfo]::InvariantCulture
                if ([decimal]::Parse($existing.InnerText, $culture) -ne [decimal]::Parse($field.InnerText, $culture)) { throw 'Existing price differs' }
            } elseif ($existing.InnerText -cne $field.InnerText) { throw 'Existing record differs' }
        }
    } else {
        $raw = $processor.ProcessRequest($ticket, $add.OuterXml)
        [xml]$response = $raw
        $rs = $response.SelectSingleNode('/QBXML/QBXMLMsgsRs/' + $packet.kind + 'Rs')
        if ($null -eq $rs -or $rs.statusCode -ne '0' -or $null -eq $rs.SelectSingleNode($kind + 'Ret')) { throw 'Add not confirmed' }
    }
    $output = @{ result='ok'; response=$raw }
} catch {
    $output = @{ result='error' }
} finally {
    if ($null -ne $ticket) { try { $processor.EndSession($ticket) } catch {} }
    if ($connected) { try { $processor.CloseConnection() } catch {} }
    if ($null -ne $processor) { $null = [Runtime.InteropServices.Marshal]::FinalReleaseComObject($processor) }
}
$output | ConvertTo-Json -Depth 8 -Compress

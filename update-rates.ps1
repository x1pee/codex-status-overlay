# Optional manual refresh. No user data is sent to the bank.
[CmdletBinding()]
param([switch]$Replace)
$ErrorActionPreference='Stop'
$root=if($env:CODEX_HOME){$env:CODEX_HOME}else{Join-Path $env:USERPROFILE '.codex'}
if(!(Test-Path -LiteralPath $root -PathType Container)){throw 'Codex home not found'}
$target=Join-Path $root 'hud-exchange.json'
if((Test-Path -LiteralPath $target) -and !$Replace){throw 'Exchange file exists. Back it up first, then use -Replace.'}
$culture=[Globalization.CultureInfo]::InvariantCulture
$today=Get-Date
$day=$today.ToString('dd\/MM\/yyyy',$culture)
$reply=Invoke-WebRequest -UseBasicParsing -Uri ('https://www.cbr.ru/scripts/XML_daily.asp?date_req='+$day) -TimeoutSec 12
$xml=New-Object System.Xml.XmlDocument
$xml.XmlResolver=$null
$xml.LoadXml($reply.Content)
$date=[DateTime]::ParseExact($xml.ValCurs.Date,'dd.MM.yyyy',$culture)
if($date.Date -gt $today.Date -or ($today.Date-$date.Date).Days -gt 12){throw 'Unexpected exchange date'}
$values=[ordered]@{as_of=$date.ToString('yyyy-MM-dd',$culture)}
foreach($code in @('USD','CNY')){
    $entry=@($xml.ValCurs.Valute | Where-Object {$_.CharCode -eq $code})
    if($entry.Count -ne 1){throw "Missing $code"}
    $rate=[decimal]::Parse($entry[0].Value.Replace(',','.'),$culture)/[decimal]$entry[0].Nominal
    if($rate -le 0 -or $rate -gt 10000){throw 'Unexpected exchange rate'}
    $values['rub_per_'+$code.ToLowerInvariant()]=$rate.ToString($culture)
}
$tmp=Join-Path $root ('hud-exchange.'+[guid]::NewGuid().ToString('N')+'.tmp')
try {
    [IO.File]::WriteAllText($tmp,($values|ConvertTo-Json -Compress))
    if($Replace -and (Test-Path -LiteralPath $target)){
        [IO.File]::Replace($tmp,$target,($target+'.'+[guid]::NewGuid().ToString('N')+'.bak'))
    } else {[IO.File]::Move($tmp,$target)}
} finally {
    if(Test-Path -LiteralPath $tmp){Remove-Item -LiteralPath $tmp}
}
[pscustomobject]$values

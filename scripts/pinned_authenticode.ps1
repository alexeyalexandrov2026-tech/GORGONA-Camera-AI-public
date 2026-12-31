#Requires -Version 7.4
# Explicit direct-distribution profile. This script never modifies a trust store.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{40}\z')][string]$Thumbprint,
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$CertificateSha256,
    [string]$File,
    [switch]$Sign,
    [switch]$CheckKey
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
Add-Type -AssemblyName System.Security.Cryptography.Pkcs

function Assert-Certificate($Certificate) {
    if (!$Certificate -or $Certificate.Thumbprint -ine $Thumbprint -or
        $Certificate.GetCertHashString('SHA256') -ine $CertificateSha256 -or
        $Certificate.Subject -ne $Certificate.Issuer -or
        $Certificate.NotBefore -gt (Get-Date) -or $Certificate.NotAfter -le (Get-Date)) {
        throw 'Unexpected or expired self-signed certificate'
    }
    $eku = $Certificate.Extensions['2.5.29.37']
    if (!$eku -or '1.3.6.1.5.5.7.3.3' -notin $eku.EnhancedKeyUsages.Value) {
        throw 'Code signing EKU required'
    }
}

if ($CheckKey -or $Sign) {
    $publisher = Get-Item -LiteralPath "Cert:\CurrentUser\My\$Thumbprint"
    Assert-Certificate $publisher
    if (!$publisher.HasPrivateKey) { throw 'Missing signing key' }
    if ($CheckKey) {
        if ($Sign -or $File) { throw 'Key preflight cannot sign or verify files' }
        return
    }
}
$path = (Resolve-Path -LiteralPath $File).ProviderPath
if ($Sign) {
    $sdk = (Get-Command signtool.exe -CommandType Application).Source
    $proof = Get-AuthenticodeSignature -LiteralPath $sdk
    if ($proof.Status -ne 'Valid' -or $proof.SignerCertificate.Subject -notmatch '(^|, )O=Microsoft Corporation(,|$)') {
        throw 'Windows SDK SignTool required'
    }
    & $sdk sign /sha1 $Thumbprint /fd SHA256 $path
    if ($LASTEXITCODE) { throw 'Signing failed' }
}

# The supported profiles are contiguous PE32/PE32+ images signed once with
# SignTool /fd SHA256. Check CMS and the covered bytes independently of CA trust.
$stream = [IO.File]::OpenRead($path)
$reader = [IO.BinaryReader]::new($stream)
$hash = [Security.Cryptography.IncrementalHash]::CreateHash([Security.Cryptography.HashAlgorithmName]::SHA256)
try {
    $actual = Get-AuthenticodeSignature -LiteralPath $path
    if ($actual.SignatureType -ne 'Authenticode' -or $actual.Status -in 'HashMismatch','NotSigned') {
        throw 'Windows could not identify an intact embedded signature'
    }
    Assert-Certificate $actual.SignerCertificate
    if ($reader.ReadUInt16() -ne 0x5a4d) { throw 'Missing executable header' }
    $stream.Position = 60
    $pe = $reader.ReadUInt32()
    $stream.Position = $pe
    if ($reader.ReadUInt32() -ne 0x4550) { throw 'Invalid PE' }
    $optional = $pe + 24
    $stream.Position = $optional
    $security = switch ($reader.ReadUInt16()) {
        523 { $optional + 144 }
        267 { $optional + 128 }
        default { throw 'Unsupported optional header' }
    }
    $stream.Position = $security
    $offset = [long]$reader.ReadUInt32()
    $size = [long]$reader.ReadUInt32()
    if ($offset -lt $security+8 -or $offset%8 -or $size%8 -or $size -gt 1MB -or
        $offset+$size -ne $stream.Length) { throw 'Invalid PE certificate table' }
    $stream.Position = $offset
    $length = $reader.ReadUInt32()
    if ($length -lt 8 -or $length -gt $size -or $size-$length -ge 8 -or
        $reader.ReadUInt16() -ne 512 -or $reader.ReadUInt16() -ne 2) {
        throw 'Expected one PKCS#7 WIN_CERTIFICATE'
    }
    $bytes = $reader.ReadBytes($size-8)
    $asn = [System.Formats.Asn1.AsnReader]::new($bytes, [System.Formats.Asn1.AsnEncodingRules]::DER)
    $der = $asn.ReadEncodedValue().ToArray()
    if ($der.Length -gt $length-8 -or $bytes.Length-$der.Length -ge 8) { throw 'Unexpected certificate length' }
    for ($i=$der.Length; $i -lt $bytes.Length; $i++) {
        if ($bytes[$i]) { throw 'Unexpected certificate padding' }
    }
    $cms = [Security.Cryptography.Pkcs.SignedCms]::new()
    $cms.Decode($der)
    $cms.CheckSignature($true)
    if ($cms.SignerInfos.Count -ne 1 -or $cms.Certificates.Count -ne 1 -or
        $cms.SignerInfos[0].UnsignedAttributes.Count -ne 0 -or
        $cms.SignerInfos[0].DigestAlgorithm.Value -ne '2.16.840.1.101.3.4.2.1' -or
        $cms.ContentInfo.ContentType.Value -ne '1.3.6.1.4.1.311.2.1.4') {
        throw 'Expected a single untimestamped SHA-256 Authenticode signature'
    }
    Assert-Certificate $cms.SignerInfos[0].Certificate
    $buffer = [byte[]]::new(1MB)
    function Add-Region([long]$Start, [long]$Stop) {
        $stream.Position = $Start
        while ($stream.Position -lt $Stop) {
            $count = $stream.Read($buffer,0,[int][Math]::Min([long]$buffer.Length, $Stop-$stream.Position))
            if (!$count) { throw 'Short PE read' }
            $hash.AppendData($buffer,0,$count)
        }
    }
    Add-Region 0 ($optional+64)
    Add-Region ($optional+68) $security
    Add-Region ($security+8) $offset
    # Entire DER SpcIndirectDataContent with SHA-256 DigestInfo, not a suffix match.
    $prefix = '304C3017060A2B06010401823702010F3009030100A004A20280003031300D060960864801650304020105000420'
    if ([Convert]::ToHexString($cms.ContentInfo.Content) -cne ($prefix + [Convert]::ToHexString($hash.GetHashAndReset()))) {
        throw 'PE digest or Authenticode content mismatch'
    }
} finally {
    $hash.Dispose()
    $reader.Dispose()
}

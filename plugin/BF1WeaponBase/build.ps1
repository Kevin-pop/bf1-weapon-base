param([Parameter(Mandatory)][string]$Frosty,[string]$Out,[switch]$CoreOnly,[switch]$Tools)
$ErrorActionPreference='Stop'
if($CoreOnly -and $Tools){throw 'Use -Tools with the compatibility build only'}
if(!$Out){$Out=Join-Path $PSScriptRoot 'bin'}
New-Item -ItemType Directory -Path $Out -Force | Out-Null
$fx="$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319"
$csc="$fx\csc.exe"
$refs=@("$Frosty\FrostyCore.dll","$Frosty\FrostySdk.dll","$fx\WPF\PresentationFramework.dll","$fx\WPF\PresentationCore.dll","$fx\WPF\WindowsBase.dll","$fx\System.Xaml.dll")|ForEach-Object {"-r:$_"}
$core=@(Get-ChildItem "$PSScriptRoot\src" -Filter *.cs|Where-Object {$_.Name -ne 'Plugin.cs'}|ForEach-Object {$_.FullName})
$adapter=@(Get-ChildItem "$PSScriptRoot\Compiler" -Filter *.cs | ForEach-Object {$_.FullName})
$files=$core
if(!$CoreOnly){$files=$core+$adapter+@('-define:COMPAT')}
& $csc -nologo -optimize+ -platform:x64 -utf8output -target:library "-out:$Out\BF1WeaponBase.dll" @refs @files "$PSScriptRoot\src\Plugin.cs"
if($LASTEXITCODE){throw 'DLL build failed'}
if(!$CoreOnly){
 & $csc -nologo -optimize+ -platform:x64 -utf8output -define:COMPAT "-out:$Out\BankTool.exe" @core @adapter "$PSScriptRoot\tools\Driver.cs"
 if($LASTEXITCODE){throw 'BankTool build failed'}
 if($Tools){
  & $csc -nologo -optimize+ -platform:x64 -utf8output -define:COMPAT "-out:$Out\AntTool.exe" @core @adapter "$PSScriptRoot\tools\AntTool.cs"
  if($LASTEXITCODE){throw 'AntTool build failed'}
 }
}
Get-FileHash "$Out\BF1WeaponBase.dll" |Format-List Hash

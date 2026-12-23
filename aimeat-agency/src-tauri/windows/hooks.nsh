; An older installer stops here when a newer version is on the computer, before its first page.
;
; Tauri's own setting is not enough. With `allowDowngrades: false` the page "a newer version is installed"
; still lets the person go on: it only greys out "do not uninstall", so pressing Next removes the newer
; version and installs the older one (read in tauri-cli 2.13.1, pages/reinstall.nsh). That happened to the
; owner on 2026-12-23 with a 2.2.0 file from the day before, and the app then asked to be updated at once.
; The setting still covers what shows no page: a silent, a passive and an update installation, and the MSI.
;
; Tauri includes this file before it has defined the version and the product, so the function waits in the
; macro that Tauri inserts beside its last page. This file is UTF-8 WITH a byte order mark: makensis reads
; the Finnish letters wrong without one.

!define MUI_CUSTOMFUNCTION_GUIINIT StopIfNewerInstalled

!macro NSIS_HOOK_PREFINISHPAGE
Function StopIfNewerInstalled
  Call FindWixInstall
  ${If} $WixSearchResult != ""
    ReadRegStr $ExistingVersion HKLM "$WixSearchResult" "DisplayVersion"
  ${Else}
    ReadRegStr $ExistingVersion SHCTX "${UNINSTKEY}" "DisplayVersion"
  ${EndIf}
  ${If} $ExistingVersion == ""
    Return
  ${EndIf}
  nsis_tauri_utils::SemverCompare "${VERSION}" $ExistingVersion
  Pop $VersionCompareResult
  ${If} $VersionCompareResult <> -1
    Return
  ${EndIf}
  System::Call 'kernel32::GetUserDefaultUILanguage() i.r0'
  IntOp $0 $0 & 0x3FF
  ${If} $0 = 0x0B
    MessageBox MB_OK|MB_ICONINFORMATION "Koneellasi on jo uudempi versio, $ExistingVersion. Tämä asennustiedosto on vanhempi, ${VERSION}, joten mitään ei muutettu.$\n$\nAvaa sovellus tavalliseen tapaan. Se kertoo itse, kun uusi versio on saatavilla. Voit poistaa tämän asennustiedoston."
  ${Else}
    MessageBox MB_OK|MB_ICONINFORMATION "This computer already has a newer version, $ExistingVersion. This installation file is older, ${VERSION}, so nothing was changed.$\n$\nOpen the app as usual. It tells you by itself when a new version is available. You can delete this installation file."
  ${EndIf}
  SetErrorLevel 3
  Quit
FunctionEnd
!macroend

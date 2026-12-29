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

; WHAT THE UNINSTALLER TAKES. Tauri's own page asks with the box "Delete the application data". Tauri then
; deletes the window's own data (cookies and the like) and knows nothing of %LOCALAPPDATA%\aimeat-agency, where
; the agents, the keys and the app's Python are. remove-data.ps1 beside this file deletes those: it names the
; folders, handles the long paths and does not follow a link out of them. It never deletes on an update
; (/UPDATE), and without the box nothing is deleted and the person is told where the data is.
;
; AIMEAT keeps the computer's keys valid until the person removes the computer there, so the last words say
; where that is done. The uninstaller does not do it: it would need the network and a key that still works.

!macro AGENCY_REMOVE_DATA STEP
  InitPluginsDir
  File "/oname=$PLUGINSDIR\remove-data.ps1" "${TAURIDIR}\windows\remove-data.ps1"
  SetShellVarContext current
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\remove-data.ps1" -Step ${STEP} -Local "$LOCALAPPDATA" -Install "$INSTDIR"'
  Pop $R0 ; the exit code, or "error" when it could not run
  Pop $R1 ; what it wrote: one address on each line
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; Before a file is deleted. The person has pressed Uninstall, and ending the window's program alone leaves
  ; the agents' programs holding their files.
  !insertmacro AGENCY_REMOVE_DATA stop
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    StrCpy $R2 "" ; the words
    StrCpy $R3 "" ; the first page to open
    System::Call 'kernel32::GetUserDefaultUILanguage() i.r0'
    IntOp $0 $0 & 0x3FF
    ${If} $DeleteAppDataCheckboxState = 1
      ${If} $0 = 0x0B
        DetailPrint "Poistetaan sovelluksen tiedot ja avaimet. Tämä voi kestää muutaman minuutin."
      ${Else}
        DetailPrint "Deleting the app's data and keys. This can take a few minutes."
      ${EndIf}
      !insertmacro AGENCY_REMOVE_DATA remove
      DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" "${PRODUCTNAME}"
      RMDir "$LOCALAPPDATA\aimeat-agency" ; only when it is empty
      RMDir "$INSTDIR"
      ${If} $R0 == "0"
        ${If} $0 = 0x0B
          StrCpy $R2 "Sovellus, sen tiedot ja avaimet on poistettu tältä koneelta."
        ${Else}
          StrCpy $R2 "The app, its data and its keys are deleted from this computer."
        ${EndIf}
      ${Else}
        ${If} $0 = 0x0B
          StrCpy $R2 "Sovellus on poistettu, mutta kaikkia sen tietoja ei voitu poistaa. Käynnistä tietokone uudelleen ja poista tämä kansio itse:$\n$LOCALAPPDATA\aimeat-agency"
        ${Else}
          StrCpy $R2 "The app is removed, but some of its data could not be deleted. Restart the computer and delete this folder yourself:$\n$LOCALAPPDATA\aimeat-agency"
        ${EndIf}
        SetErrorLevel 2
      ${EndIf}
      ${If} $R1 != ""
      ${AndIf} $R1 != "error"
        ; The first line, for the browser.
        StrCpy $R4 0
        ${Do}
          StrCpy $R5 $R1 1 $R4
          ${If} $R5 == ""
          ${OrIf} $R5 == "$\r"
          ${OrIf} $R5 == "$\n"
            ${ExitDo}
          ${EndIf}
          IntOp $R4 $R4 + 1
        ${Loop}
        StrCpy $R3 $R1 $R4
        StrCpy $R5 $R3 4
        ${If} $R5 != "http"
          StrCpy $R3 ""
        ${EndIf}
      ${EndIf}
    ${ElseIf} ${FileExists} "$LOCALAPPDATA\aimeat-agency\runtime\*.*"
      ${If} $0 = 0x0B
        StrCpy $R2 "Sovellus on poistettu. Sen tiedot ja avaimet jäivät tälle koneelle kansioon$\n$LOCALAPPDATA\aimeat-agency$\n$\nJos asennat sovelluksen uudelleen, se jatkaa siitä, mihin jäi. Jos et enää tarvitse sitä, poista kansio ja paina AIMEATin Agentit-sivulla Poista tietokone."
      ${Else}
        StrCpy $R2 "The app is removed. Its data and keys are still on this computer, in the folder$\n$LOCALAPPDATA\aimeat-agency$\n$\nIf you install the app again, it goes on from where it was. If you do not need it any more, delete the folder and press Remove computer on the Agents page in AIMEAT."
      ${EndIf}
    ${EndIf}
    ${IfNot} ${Silent}
    ${AndIf} $PassiveMode <> 1
    ${AndIf} $R2 != ""
      ${If} $R3 == ""
        MessageBox MB_OK|MB_ICONINFORMATION "$R2"
      ${Else}
        ${If} $0 = 0x0B
          StrCpy $R2 "$R2$\n$\nTee vielä yksi asia. AIMEAT pitää tämän tietokoneen avaimet voimassa, kunnes poistat tietokoneen siellä. Avaa tämä sivu ja paina Poista tietokone:$\n$R1$\nAvataanko sivu nyt?"
        ${Else}
          StrCpy $R2 "$R2$\n$\nThere is one more thing to do. AIMEAT keeps this computer's keys valid until you remove the computer there. Press Remove computer on this page:$\n$R1$\nOpen the page now?"
        ${EndIf}
        MessageBox MB_YESNO|MB_ICONINFORMATION "$R2" IDNO +2
        ExecShell "open" "$R3"
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

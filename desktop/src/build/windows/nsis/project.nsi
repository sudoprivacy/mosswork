Unicode true

# mosswork desktop NSIS installer.
# Built by `wails3 task package` on a Windows runner:
#   makensis -DARG_WAILS_AMD64_BINARY=..\..\..\bin\mosswork.exe project.nsi
#   makensis -DARG_WAILS_ARM64_BINARY=..\..\..\bin\mosswork.exe project.nsi

# Written by stamp_version.py nsis-defines (pep440 display + X.X.X.X file version).
!include /nonfatal "version_defines.nsh"
!include "wails_tools.nsh"

SetCompressor /SOLID lzma

# VI*Version must be numeric X.X.X.X. Display strings may be pep440 (e.g. 1.0.2b1).
!ifndef INFO_FILEVERSION
    !define INFO_FILEVERSION "${INFO_PRODUCTVERSION}.0"
!endif
VIProductVersion "${INFO_FILEVERSION}"
VIFileVersion    "${INFO_FILEVERSION}"

VIAddVersionKey "CompanyName"     "${INFO_COMPANYNAME}"
VIAddVersionKey "FileDescription" "${INFO_PRODUCTNAME} Installer"
VIAddVersionKey "ProductVersion"  "${INFO_PRODUCTVERSION}"
VIAddVersionKey "FileVersion"     "${INFO_PRODUCTVERSION}"
VIAddVersionKey "LegalCopyright"  "${INFO_COPYRIGHT}"
VIAddVersionKey "ProductName"     "${INFO_PRODUCTNAME}"

ManifestDPIAware true

!include "MUI.nsh"

!define MUI_ICON "..\icon.ico"
!define MUI_UNICON "..\icon.ico"
!define MUI_FINISHPAGE_NOAUTOCLOSE
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\${PRODUCT_EXECUTABLE}"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_RESERVEFILE_LANGDLL

Name "${INFO_PRODUCTNAME}"
!ifndef INSTALLER_OUTFILE
    !define INSTALLER_OUTFILE "..\..\..\bin\${INFO_PROJECTNAME}-desktop-windows-${ARCH}-${INFO_PRODUCTVERSION}.exe"
!endif
OutFile "${INSTALLER_OUTFILE}"
!if "${WAILS_INSTALL_SCOPE}" == "user"
    InstallDir "$LOCALAPPDATA\Programs\${MOSSWORK_INSTALL_DIR_NAME}"
!else
    InstallDir "$PROGRAMFILES64\${MOSSWORK_INSTALL_DIR_NAME}"
!endif
ShowInstDetails show

Var StageUpdate

Function .onInit
    IfSilent skipLang
    !insertmacro MUI_LANGDLL_DISPLAY
    skipLang:
    !insertmacro wails.checkArchitecture
FunctionEnd

Section
    ${GetParameters} $R0
    ClearErrors
    ${GetOptions} $R0 "/MOSSWORKSTAGE" $R1
    IfErrors fullInstall
    StrCpy $StageUpdate "stage"
    Goto writeClient
    fullInstall:
    StrCpy $StageUpdate ""
    !insertmacro wails.setShellContext

    !insertmacro wails.webview2runtime

    writeClient:
    SetOutPath $INSTDIR

    !insertmacro wails.files
    StrCmp $StageUpdate "stage" done
    !ifdef MOSSWORK_COMPANY_RUNTIME_ZIP
        File "/oname=${MOSSWORK_COMPANY_RUNTIME_NAME}" "${MOSSWORK_COMPANY_RUNTIME_ZIP}"
    !endif

    !ifdef MOSSWORK_COMPANY_OFFLINE
        ; Server preconfiguration is optional. Continue if it cannot be applied.
        nsExec::Exec '"$INSTDIR\${PRODUCT_EXECUTABLE}" --apply-installer-origin "$EXEFILE"'
        Pop $0
    !endif

    ; Replace shortcuts from the previous display name during upgrades.
    Delete "$SMPROGRAMS\mosswork.lnk"
    Delete "$DESKTOP\mosswork.lnk"
    CreateShortcut "$SMPROGRAMS\${INFO_PRODUCTNAME}.lnk" "$INSTDIR\${PRODUCT_EXECUTABLE}"
    CreateShortcut "$DESKTOP\${INFO_PRODUCTNAME}.lnk" "$INSTDIR\${PRODUCT_EXECUTABLE}"

    !insertmacro wails.associateFiles
    !insertmacro wails.associateCustomProtocols

    !insertmacro wails.writeUninstaller
    done:
SectionEnd

Section "uninstall"
    !insertmacro wails.setShellContext

    RMDir /r "$AppData\${PRODUCT_EXECUTABLE}"

    ; Employee workspaces live beside the application. Remove only files owned
    ; by the installer; never recursively delete project data on uninstall.
    Delete "$INSTDIR\${PRODUCT_EXECUTABLE}"
    !ifdef MOSSWORK_COMPANY_RUNTIME_NAME
        Delete "$INSTDIR\${MOSSWORK_COMPANY_RUNTIME_NAME}"
    !endif

    Delete "$SMPROGRAMS\${INFO_PRODUCTNAME}.lnk"
    Delete "$DESKTOP\${INFO_PRODUCTNAME}.lnk"

    !insertmacro wails.unassociateFiles
    !insertmacro wails.unassociateCustomProtocols

    !insertmacro wails.deleteUninstaller
    RMDir "$INSTDIR"
SectionEnd

; 影幕录播（LiveCap-Danmaku）Windows 安装包脚本（Inno Setup 6）
; 由 build_public_release.py 通过 /DAppVersion=... /DSourceDir=... /DOutputDir=... 调用

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\src\build-output\public-v0.1.0\LiveCap-Danmaku"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\发布产物\LiveCap-Danmaku-v0.1.0"
#endif
#ifndef IconFile
  #define IconFile "..\backend\assets\recorder.ico"
#endif
#ifndef LicenseFile
  #define LicenseFile "..\..\LICENSE"
#endif

[Setup]
AppId={{8F3E9C7B-4D2A-4F61-B9A8-2C6E7D10A5F2}
AppName=影幕录播 (LiveCap-Danmaku)
AppVersion={#AppVersion}
AppVerName=影幕录播 v{#AppVersion}
AppPublisher=LiveCap-Danmaku
AppPublisherURL=https://github.com/wentao-sun/LiveCap
AppSupportURL=https://github.com/wentao-sun/LiveCap/issues
; 默认安装在当前用户本地目录，确保应用可直接读写 config/、downloads/ 与 logs/，无需管理员权限
DefaultDirName={autopf}\LiveCap-Danmaku
PrivilegesRequired=lowest
DefaultGroupName=影幕录播
AllowNoIcons=yes
LicenseFile={#LicenseFile}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\DouyinLiveRecorderWeb.exe
OutputDir={#OutputDir}
OutputBaseFilename=LiveCap-Danmaku-Setup-v{#AppVersion}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式（影幕录播）"; GroupDescription: "附加任务:"

[Files]
; 配置文件使用 onlyifdoesntexist，覆盖升级安装时绝不覆盖用户已有的房间列表与录制设置
Source: "{#SourceDir}\config\*"; DestDir: "{app}\config"; Flags: ignoreversion recursesubdirs createallsubdirs onlyifdoesntexist
; 其余程序文件、内置 FFmpeg、依赖库、许可证与说明全量覆盖更新
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "config\*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\影幕录播"; Filename: "{app}\DouyinLiveRecorderWeb.exe"; WorkingDir: "{app}"
Name: "{group}\使用说明"; Filename: "{app}\使用说明.txt"
Name: "{group}\卸载 影幕录播"; Filename: "{uninstallexe}"
Name: "{autodesktop}\影幕录播"; Filename: "{app}\DouyinLiveRecorderWeb.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\DouyinLiveRecorderWeb.exe"; Description: "立即启动 影幕录播"; Flags: nowait postinstall skipifsilent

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
#ifndef MessagesDir
  #define MessagesDir "languages"
#endif

[Setup]
AppId={{8F3E9C7B-4D2A-4F61-B9A8-2C6E7D10A5F2}
AppName=影幕录播 (LiveCap-Danmaku)
AppVersion={#AppVersion}
AppVerName=影幕录播 v{#AppVersion}
AppPublisher=LiveCap-Danmaku
AppPublisherURL=https://github.com/wentao-sun/LiveCap
AppSupportURL=https://github.com/wentao-sun/LiveCap/issues
; 默认安装在当前用户本地目录，无需管理员权限；程序目录允许读写 config/、downloads/ 与 logs/
DefaultDirName={localappdata}\Programs\LiveCap-Danmaku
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
; 不强杀正在运行的录制进程：安装前由 [Code] 检测实例并提示用户先从托盘正常退出
CloseApplications=no
RestartApplications=no
; 主程序运行时创建的命名互斥量（与后端约定；后端未创建时不影响安装）
AppMutex=Local\LiveCap-Danmaku-Mutex

[Languages]
Name: "chinesesimplified"; MessagesFile: "{#MessagesDir}\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式（影幕录播）"; GroupDescription: "附加任务:"

[Files]
; 干净默认配置目录：升级安装时绝不覆盖用户已有的房间列表与录制设置
Source: "{#SourceDir}\config\*"; DestDir: "{app}\config"; Flags: ignoreversion recursesubdirs createallsubdirs onlyifdoesntexist uninsneveruninstall
; 用户定时计划与弹幕配置：仅在目标不存在时放入初始文件，不冲掉用户现有计划/弹幕配置
Source: "{#SourceDir}\automation.json"; DestDir: "{app}"; Flags: onlyifdoesntexist skipifsourcedoesntexist uninsneveruninstall
Source: "{#SourceDir}\danmaku.json"; DestDir: "{app}"; Flags: onlyifdoesntexist skipifsourcedoesntexist uninsneveruninstall
; 其余程序文件、内置 FFmpeg、许可证与说明全量覆盖更新（排除上面已单独处理的配置）
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "config\*,automation.json,danmaku.json"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\影幕录播"; Filename: "{app}\DouyinLiveRecorderWeb.exe"; WorkingDir: "{app}"
Name: "{group}\使用说明"; Filename: "{app}\使用说明.txt"
Name: "{group}\卸载 影幕录播"; Filename: "{uninstallexe}"
Name: "{autodesktop}\影幕录播"; Filename: "{app}\DouyinLiveRecorderWeb.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\DouyinLiveRecorderWeb.exe"; Description: "立即启动 影幕录播"; Flags: nowait postinstall skipifsilent

[Code]
function IsAppRunning: Boolean;
var
  locator, service, processes: Variant;
begin
  Result := False;
  // 通过 WMI 查询主程序进程名；不枚举、不终止任何录制子进程
  try
    locator := CreateOleObject('WbemScripting.SWbemLocator');
    service := locator.ConnectServer('localhost', 'root\cimv2');
    processes := service.ExecQuery('SELECT Name FROM Win32_Process WHERE Name = ''DouyinLiveRecorderWeb.exe''');
    Result := processes.Count > 0;
  except
    Result := False;
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  // 仅检测主程序实例；不强杀录制进程，提示用户先从托盘正常退出以保存录制与弹幕
  if IsAppRunning then begin
    MsgBox('检测到 影幕录播 正在运行。' #13#10 '请先从系统托盘正常退出软件（等待录制收尾与弹幕保存）后，再继续安装。',
      mbError, MB_OK);
    Result := False;
  end;
end;

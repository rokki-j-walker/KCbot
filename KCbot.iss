; =============================================================================
; KCbot.iss - инсталлер KCbot (Inno Setup 7)
;
; Компиляция:
;   1. Собрать портабл:   py -m PyInstaller KCbot.spec --noconfirm --clean
;   2. Собрать инсталлер: ISCC.exe KCbot.iss
;      (путь к ISCC зависит от места установки Inno Setup; в этом проекте
;       используется "C:\Program Files\utils\Inno Setup 7\ISCC.exe")
;   Результат: Setup\KCbot-<версия>.exe
;
; Требование: Inno Setup 7 (https://jrsoftware.org/isinfo.php) - в проекте
; не входит, ставится отдельно.
; =============================================================================

#define MyAppName "KCbot"
#define MyAppVersion "0.1c"
#define MyAppPublisher "rokki-j-walker"
#define MyAppURL "https://github.com/rokki-j-walker/KCbot"
#define MyAppExeName "KCbot.exe"
#define MyBuildDir "dist\KCbot"

[Setup]
AppId={{7B2E4C10-9A5D-4E7B-8F31-5C6D2A9E04B1}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
; E3: VersionInfoVersion обязан быть ЧИСЛОВЫМ (форма x.x.x.x) - из
; "0.1c" Inno собрал бы 0.0.0.0. Буквенная версия живёт в
; VersionInfoTextVersion (строка) и в AppVersion (диалог установки).
VersionInfoVersion=0.1.0.0
VersionInfoTextVersion={#MyAppVersion}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=Setup
OutputBaseFilename=KCbot-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
; Тёмная тема установщика (Inno Setup 7: режимы light/dark/dynamic).
; 'dark' - принудительно; 'dynamic' - следовать за настройкой Windows.
; Работает и для Setup, и для Uninstall; иконки и картинки заменяются
; встроенной тёмной версией, пользовательская иконка приложения остаётся.
WizardStyle=modern dark
; Приложение - оконное (без консоли), но лаунчер порождает python-процессы,
; поэтому при закрытии во время обучения нужно успеть убить дочерние.
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
SetupIconFile=assets\kc_bot.ico

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#MyBuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

; E3: политика данных - %APPDATA%\KCbot (конфиг, обучение, сейвы, логи)
; ПЕРЕЖИВАЕТ деинсталляцию намеренно (пользовательские настройки и
; прогресс не удаляются молча; отдельная опция «удалить все данные» -
; задача в плане). Записей {app}\logs и {app}\build здесь больше НЕТ:
; приложение в каталог установки ничего не пишет (data_dir() ->
; %APPDATA%), эти пути были мёртвыми.

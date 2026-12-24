// Jarvis Native Windows 11 Launcher, Animated Startup Popup & Multi-Tab Settings Dashboard
// Strict C# 5 (.NET Framework 4.x) compiled with C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe
//
// Modes:
//   Jarvis.exe                        -> Launches Jarvis immediately + System Tray Dashboard
//   Jarvis.exe --startup-prompt       -> Sleek dark animated Windows 11 startup confirmation popup
//   Jarvis.exe --settings             -> Opens the Jarvis Settings & Dashboard window directly
//   Jarvis.exe --always-live          -> Launches directly in Always-Live continuous mode
//   Jarvis.exe --console              -> Launches with visible console window

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using System.Xml;

namespace JarvisLauncher
{
    internal enum LaunchChoice
    {
        Cancel,
        WakeWord,
        AlwaysLive
    }

    internal static class Theme
    {
        public static readonly Color BgCanvas = Color.FromArgb(11, 17, 32);
        public static readonly Color BgRail = Color.FromArgb(15, 23, 42);
        public static readonly Color BgCard = Color.FromArgb(19, 29, 49);
        public static readonly Color BgCardHover = Color.FromArgb(27, 41, 66);
        public static readonly Color BgInput = Color.FromArgb(13, 20, 36);
        public static readonly Color BorderSubtle = Color.FromArgb(35, 50, 74);
        public static readonly Color BorderStrong = Color.FromArgb(51, 65, 85);
        public static readonly Color Cyan = Color.FromArgb(14, 165, 233);
        public static readonly Color CyanBright = Color.FromArgb(56, 189, 248);
        public static readonly Color CyanLight = Color.FromArgb(125, 211, 252);
        public static readonly Color Indigo = Color.FromArgb(99, 102, 241);
        public static readonly Color IndigoBright = Color.FromArgb(129, 140, 248);
        public static readonly Color Green = Color.FromArgb(16, 185, 129);
        public static readonly Color Amber = Color.FromArgb(245, 158, 11);
        public static readonly Color Red = Color.FromArgb(220, 38, 38);
        public static readonly Color TextPrimary = Color.FromArgb(248, 250, 252);
        public static readonly Color TextSecondary = Color.FromArgb(148, 163, 184);
        public static readonly Color TextMuted = Color.FromArgb(100, 116, 139);

        public static GraphicsPath RoundedRect(Rectangle b, int r)
        {
            int d = r * 2;
            GraphicsPath path = new GraphicsPath();
            path.AddArc(b.X, b.Y, d, d, 180, 90);
            path.AddArc(b.Right - d, b.Y, d, d, 270, 90);
            path.AddArc(b.Right - d, b.Bottom - d, d, d, 0, 90);
            path.AddArc(b.X, b.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    internal static class NativeMethods
    {
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWCP_ROUND = 2;

        public const int WM_NCLBUTTONDOWN = 0x00A1;
        public const int HT_CAPTION = 0x2;

        public const int JobObjectExtendedLimitInformation = 9;
        public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("user32.dll")]
        public static extern bool ReleaseCapture();

        [DllImport("user32.dll")]
        public static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        public static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll")]
        public static extern bool SetInformationJobObject(IntPtr hJob, int infoType, IntPtr lpJobObjectInfo, uint cbJobObjectInfoLength);

        [DllImport("kernel32.dll")]
        public static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll")]
        public static extern bool CloseHandle(IntPtr hObject);

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct IO_COUNTERS
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }

        public static void EnablePerMonitorDpi()
        {
            try { SetProcessDpiAwarenessContext(new IntPtr(-4)); }
            catch { try { SetProcessDPIAware(); } catch { } }
        }

        public static void ApplyWin11DarkChrome(IntPtr handle)
        {
            try
            {
                int dark = 1;
                DwmSetWindowAttribute(handle, DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int));
                int round = DWMWCP_ROUND;
                DwmSetWindowAttribute(handle, DWMWA_WINDOW_CORNER_PREFERENCE, ref round, sizeof(int));
                int border = 0x004A3223; // BGR for #23324A
                DwmSetWindowAttribute(handle, DWMWA_BORDER_COLOR, ref border, sizeof(int));
            }
            catch { }
        }

        public static void DragWindow(Form form)
        {
            ReleaseCapture();
            SendMessage(form.Handle, WM_NCLBUTTONDOWN, new IntPtr(HT_CAPTION), IntPtr.Zero);
        }

        public static IntPtr CreateKillOnCloseJob()
        {
            IntPtr job = CreateJobObject(IntPtr.Zero, null);
            if (job == IntPtr.Zero) return IntPtr.Zero;

            JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            int length = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            IntPtr ptr = Marshal.AllocHGlobal(length);
            try
            {
                Marshal.StructureToPtr(info, ptr, false);
                if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, ptr, (uint)length))
                {
                    CloseHandle(job);
                    return IntPtr.Zero;
                }
            }
            finally { Marshal.FreeHGlobal(ptr); }
            return job;
        }
    }

    // =========================================================================
    // Shared Configuration (%LOCALAPPDATA%\Jarvis\config.json)
    // =========================================================================

    [DataContract]
    internal sealed class JarvisConfig
    {
        [DataMember(Name = "schema_version", EmitDefaultValue = true)] public int SchemaVersion;
        [DataMember(Name = "startup_enabled", EmitDefaultValue = true)] public bool StartupEnabled;
        [DataMember(Name = "startup_behavior", EmitDefaultValue = true)] public string StartupBehavior;
        [DataMember(Name = "startup_delay_seconds", EmitDefaultValue = true)] public int StartupDelaySeconds;
        [DataMember(Name = "default_mode", EmitDefaultValue = true)] public string DefaultMode;
        [DataMember(Name = "wake_word", EmitDefaultValue = true)] public string WakeWord;
        [DataMember(Name = "wake_threshold", EmitDefaultValue = true)] public double WakeThreshold;
        [DataMember(Name = "vad_threshold", EmitDefaultValue = true)] public double VadThreshold;
        [DataMember(Name = "wake_patience", EmitDefaultValue = true)] public int WakePatience;
        [DataMember(Name = "post_standby_cooldown", EmitDefaultValue = true)] public double PostStandbyCooldown;
        [DataMember(Name = "min_speech_rms", EmitDefaultValue = true)] public int MinSpeechRms;
        [DataMember(Name = "hotkey", EmitDefaultValue = true)] public string Hotkey;
        [DataMember(Name = "model", EmitDefaultValue = true)] public string Model;
        [DataMember(Name = "voice", EmitDefaultValue = true)] public string Voice;
        [DataMember(Name = "mic_index", EmitDefaultValue = true)] public int? MicIndex;
        [DataMember(Name = "speaker_index", EmitDefaultValue = true)] public int? SpeakerIndex;
        [DataMember(Name = "enable_echo_gate", EmitDefaultValue = true)] public bool EnableEchoGate;
        [DataMember(Name = "enable_chimes", EmitDefaultValue = true)] public bool EnableChimes;
        [DataMember(Name = "enable_pc_control", EmitDefaultValue = true)] public bool EnablePcControl;
        [DataMember(Name = "enable_screen_vision", EmitDefaultValue = true)] public bool EnableScreenVision;
        [DataMember(Name = "vision_mode", EmitDefaultValue = true)] public string VisionMode;
        [DataMember(Name = "screen_fps", EmitDefaultValue = true)] public double ScreenFps;
        [DataMember(Name = "enable_overlay", EmitDefaultValue = true)] public bool EnableOverlay;
        [DataMember(Name = "hud_enabled", EmitDefaultValue = true)] public bool HudEnabled;
        [DataMember(Name = "hud_monitor", EmitDefaultValue = true)] public string HudMonitor;
        [DataMember(Name = "hud_corner", EmitDefaultValue = true)] public string HudCorner;
        [DataMember(Name = "hud_opacity", EmitDefaultValue = true)] public double HudOpacity;
        [DataMember(Name = "hud_card_opacity", EmitDefaultValue = true)] public double HudCardOpacity;
        [DataMember(Name = "hud_font_scale", EmitDefaultValue = true)] public double HudFontScale;
        [DataMember(Name = "hud_acrylic", EmitDefaultValue = true)] public bool HudAcrylic;
        [DataMember(Name = "confirm_destructive", EmitDefaultValue = true)] public bool ConfirmDestructive;
        [DataMember(Name = "show_console", EmitDefaultValue = true)] public bool ShowConsole;
        [DataMember(Name = "smart_screen_tokens", EmitDefaultValue = true)] public bool SmartScreenTokens;
        [DataMember(Name = "perplexity_api_key", EmitDefaultValue = true)] public string PerplexityApiKey;
        [DataMember(Name = "firecrawl_api_key", EmitDefaultValue = true)] public string FirecrawlApiKey;

        public JarvisConfig()
        {
            ApplyDefaults();
        }

        [OnDeserializing]
        private void OnDeserializing(StreamingContext ctx)
        {
            ApplyDefaults();
        }

        public void ApplyDefaults()
        {
            SchemaVersion = 1;
            StartupEnabled = true;
            StartupBehavior = "wake_word";
            StartupDelaySeconds = 3;
            DefaultMode = "wake_word";
            WakeWord = "hey_jarvis";
            WakeThreshold = 0.55;
            VadThreshold = 0.35;
            WakePatience = 2;
            PostStandbyCooldown = 3.0;
            MinSpeechRms = 80;
            Hotkey = "ctrl+alt+v";
            Model = "gemini-4-live";
            Voice = "fr-fr-assistant-2";
            MicIndex = null;
            SpeakerIndex = null;
            EnableEchoGate = true;
            EnableChimes = true;
            EnablePcControl = true;
            EnableScreenVision = true;
            VisionMode = "speech_gated";
            ScreenFps = 0.5;
            EnableOverlay = true;
            HudEnabled = true;
            HudMonitor = "primary";
            HudCorner = "top_right";
            HudOpacity = 0.80;
            HudCardOpacity = 0.60;
            HudFontScale = 1.15;
            HudAcrylic = false;
            ConfirmDestructive = true;
            ShowConsole = false;
            SmartScreenTokens = true;
            PerplexityApiKey = "";
            FirecrawlApiKey = "";
        }

        public void Normalize()
        {
            if (WakeThreshold < 0.15) WakeThreshold = 0.15;
            if (WakeThreshold > 0.95) WakeThreshold = 0.95;
            if (VadThreshold < 0.0) VadThreshold = 0.0;
            if (VadThreshold > 0.95) VadThreshold = 0.95;
            if (WakePatience < 1) WakePatience = 1;
            if (WakePatience > 6) WakePatience = 6;
            if (PostStandbyCooldown < 0.5) PostStandbyCooldown = 0.5;
            if (PostStandbyCooldown > 15.0) PostStandbyCooldown = 15.0;
            if (ScreenFps < 0.2) ScreenFps = 0.2;
            if (ScreenFps > 2.0) ScreenFps = 2.0;
            if (VisionMode != "speech_gated" && VisionMode != "on_demand" && VisionMode != "live_eco")
                VisionMode = "speech_gated";
            if (StartupDelaySeconds < 0) StartupDelaySeconds = 0;
            if (StartupDelaySeconds > 30) StartupDelaySeconds = 30;
            if (string.IsNullOrWhiteSpace(WakeWord)) WakeWord = "hey_jarvis";
            if (string.IsNullOrWhiteSpace(Model)) Model = "gemini-4-live";
            if (string.IsNullOrWhiteSpace(Voice)) Voice = "fr-fr-assistant-2";
            if (string.IsNullOrWhiteSpace(Hotkey)) Hotkey = "ctrl+alt+v";
            if (StartupBehavior != "prompt" && StartupBehavior != "wake_word" && StartupBehavior != "always_live")
                StartupBehavior = "wake_word";
            if (PerplexityApiKey == null) PerplexityApiKey = "";
            if (FirecrawlApiKey == null) FirecrawlApiKey = "";
            if (DefaultMode != "wake_word" && DefaultMode != "always_live")
                DefaultMode = "wake_word";
            if (string.IsNullOrWhiteSpace(HudMonitor)) HudMonitor = "primary";
            if (HudCorner != "top_right" && HudCorner != "top_left" && HudCorner != "bottom_right" && HudCorner != "bottom_left")
                HudCorner = "top_right";
            if (HudOpacity < 0.35) HudOpacity = 0.35;
            if (HudOpacity > 1.00) HudOpacity = 1.00;
            if (HudCardOpacity < 0.25) HudCardOpacity = 0.25;
            if (HudCardOpacity > 0.96) HudCardOpacity = 0.96;
            if (HudFontScale < 0.65) HudFontScale = 0.65;
            if (HudFontScale > 2.60) HudFontScale = 2.60;
        }

        public JarvisConfig Clone()
        {
            return (JarvisConfig)MemberwiseClone();
        }
    }

    internal static class ConfigStore
    {
        public static string DataDir
        {
            get
            {
                string dir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "Jarvis");
                Directory.CreateDirectory(dir);
                return dir;
            }
        }

        public static string ConfigPath { get { return Path.Combine(DataDir, "config.json"); } }
        public static string LogPath { get { return Path.Combine(DataDir, "jarvis.log"); } }

        public static string StartupShortcutPath
        {
            get
            {
                return Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.Startup),
                    "JarvisStartup.lnk");
            }
        }

        public static JarvisConfig Load()
        {
            JarvisConfig cfg = new JarvisConfig();
            if (!File.Exists(ConfigPath))
            {
                cfg.StartupEnabled = File.Exists(StartupShortcutPath);
                Save(cfg);
                return cfg;
            }
            try
            {
                byte[] bytes = File.ReadAllBytes(ConfigPath);
                using (MemoryStream ms = new MemoryStream(bytes))
                {
                    DataContractJsonSerializer ser = new DataContractJsonSerializer(typeof(JarvisConfig));
                    JarvisConfig loaded = ser.ReadObject(ms) as JarvisConfig;
                    if (loaded != null) cfg = loaded;
                }
            }
            catch { }
            cfg.Normalize();
            return cfg;
        }

        public static void Save(JarvisConfig cfg)
        {
            cfg.Normalize();
            string tmp = ConfigPath + ".tmp";
            using (MemoryStream ms = new MemoryStream())
            {
                using (XmlDictionaryWriter writer = JsonReaderWriterFactory.CreateJsonWriter(
                    ms, new UTF8Encoding(false), false, true, "  "))
                {
                    DataContractJsonSerializer ser = new DataContractJsonSerializer(typeof(JarvisConfig));
                    ser.WriteObject(writer, cfg);
                    writer.Flush();
                }
                File.WriteAllBytes(tmp, ms.ToArray());
            }
            if (File.Exists(ConfigPath))
            {
                try { File.Replace(tmp, ConfigPath, null); }
                catch
                {
                    File.Delete(ConfigPath);
                    File.Move(tmp, ConfigPath);
                }
            }
            else
            {
                File.Move(tmp, ConfigPath);
            }
        }

        public static void SyncStartupShortcut(JarvisConfig cfg, string projectDir)
        {
            string lnkPath = StartupShortcutPath;
            try
            {
                if (!cfg.StartupEnabled)
                {
                    if (File.Exists(lnkPath)) File.Delete(lnkPath);
                    return;
                }

                string exePath = Application.ExecutablePath;
                List<string> args = new List<string>();
                if (cfg.StartupBehavior == "prompt") args.Add("--startup-prompt");
                else if (cfg.StartupBehavior == "always_live") args.Add("--always-live");
                else args.Add("--wake-mode");
                if (cfg.StartupDelaySeconds > 0)
                {
                    args.Add("--delay");
                    args.Add(cfg.StartupDelaySeconds.ToString(CultureInfo.InvariantCulture));
                }

                Type shellType = Type.GetTypeFromProgID("WScript.Shell");
                if (shellType == null) return;
                object shell = Activator.CreateInstance(shellType);
                object shortcut = shellType.InvokeMember(
                    "CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
                Type scType = shortcut.GetType();
                scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { exePath });
                scType.InvokeMember("Arguments", BindingFlags.SetProperty, null, shortcut, new object[] { string.Join(" ", args.ToArray()) });
                scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { projectDir });
                scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { exePath + ",0" });
                scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { "Assistant vocal Jarvis" });
                scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
                Marshal.FinalReleaseComObject(shortcut);
                Marshal.FinalReleaseComObject(shell);
            }
            catch { }
        }
    }

    // =========================================================================
    // Modern Custom GDI+ Controls (Double-Buffered, Dark Win11)
    // =========================================================================

    internal sealed class PulsingOrbControl : Control
    {
        private readonly System.Windows.Forms.Timer _timer;
        private float _angle;
        private float _pulse;

        public PulsingOrbControl()
        {
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint |
                     ControlStyles.OptimizedDoubleBuffer | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
            _timer = new System.Windows.Forms.Timer();
            _timer.Interval = 33;
            _timer.Tick += (s, e) =>
            {
                _angle = (_angle + 2.4f) % 360f;
                _pulse = (_pulse + 0.045f) % 1.0f;
                Invalidate();
            };
            _timer.Start();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && _timer != null)
            {
                _timer.Stop();
                _timer.Dispose();
            }
            base.Dispose(disposing);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;

            float cx = Width / 2f;
            float cy = Height / 2f;
            float maxR = Math.Min(Width, Height) / 2f - 3f;

            // Expanding soft pulse halo
            float pulseR = maxR * (0.45f + _pulse * 0.55f);
            int pulseAlpha = (int)((1.0f - _pulse) * 90f);
            if (pulseAlpha > 4)
            {
                using (Pen p = new Pen(Color.FromArgb(pulseAlpha, Theme.CyanBright), 2.0f))
                {
                    g.DrawEllipse(p, cx - pulseR, cy - pulseR, pulseR * 2f, pulseR * 2f);
                }
            }

            // Outer rotating tech arc
            float r1 = maxR * 0.84f;
            using (Pen p1 = new Pen(Theme.CyanBright, 2.8f))
            {
                p1.StartCap = LineCap.Round;
                p1.EndCap = LineCap.Round;
                g.DrawArc(p1, cx - r1, cy - r1, r1 * 2f, r1 * 2f, _angle, 240f);
            }

            // Inner counter-rotating arc
            float r2 = maxR * 0.58f;
            using (Pen p2 = new Pen(Theme.CyanLight, 2.0f))
            {
                p2.StartCap = LineCap.Round;
                p2.EndCap = LineCap.Round;
                g.DrawArc(p2, cx - r2, cy - r2, r2 * 2f, r2 * 2f, 360f - _angle * 1.4f, 210f);
            }

            // Glowing core
            float breathe = 0.27f + (float)Math.Sin(_pulse * Math.PI * 2.0) * 0.03f;
            float r3 = maxR * breathe;
            using (SolidBrush halo = new SolidBrush(Color.FromArgb(55, Theme.CyanBright)))
            {
                g.FillEllipse(halo, cx - r3 * 1.55f, cy - r3 * 1.55f, r3 * 3.1f, r3 * 3.1f);
            }
            using (SolidBrush core = new SolidBrush(Theme.CyanBright))
            {
                g.FillEllipse(core, cx - r3, cy - r3, r3 * 2f, r3 * 2f);
            }
            using (SolidBrush hot = new SolidBrush(Color.FromArgb(224, 242, 254)))
            {
                g.FillEllipse(hot, cx - r3 * 0.48f, cy - r3 * 0.48f, r3 * 0.96f, r3 * 0.96f);
            }
        }
    }

    internal sealed class FlatPillButton : Button
    {
        private readonly Color _normalBg;
        private readonly Color _hoverBg;
        private readonly Color _border;
        private readonly int _radius;
        private bool _hovered;

        public FlatPillButton(string text, Color normalBg, Color hoverBg, Color border, Color fore, int radius)
        {
            Text = text;
            _normalBg = normalBg;
            _hoverBg = hoverBg;
            _border = border;
            ForeColor = fore;
            _radius = radius;
            FlatStyle = FlatStyle.Flat;
            FlatAppearance.BorderSize = 0;
            Cursor = Cursors.Hand;
            Font = new Font("Segoe UI Semibold", 9.0f, FontStyle.Bold);
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }

        protected override void OnMouseEnter(EventArgs e) { _hovered = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hovered = false; Invalidate(); base.OnMouseLeave(e); }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;
            Color bg = Parent != null ? Parent.BackColor : Theme.BgCanvas;
            using (SolidBrush clr = new SolidBrush(bg)) g.FillRectangle(clr, ClientRectangle);

            Rectangle rect = new Rectangle(1, 1, Width - 3, Height - 3);
            using (GraphicsPath path = Theme.RoundedRect(rect, _radius))
            using (SolidBrush fill = new SolidBrush(_hovered ? _hoverBg : _normalBg))
            using (Pen pen = new Pen(_border, 1.0f))
            {
                g.FillPath(fill, path);
                if (_border.A > 0) g.DrawPath(pen, path);
            }
            using (StringFormat sf = new StringFormat())
            using (SolidBrush tb = new SolidBrush(Enabled ? ForeColor : Theme.TextMuted))
            {
                sf.Alignment = StringAlignment.Center;
                sf.LineAlignment = StringAlignment.Center;
                g.DrawString(Text, Font, tb, rect, sf);
            }
        }
    }

    internal sealed class ActionCardButton : Button
    {
        private readonly string _subtitle;
        private readonly string _badgeText;
        private readonly Color _accent;
        private readonly Color _idleBg;
        private readonly Color _hoverBg;
        private readonly string _glyph;
        private bool _hovered;

        public ActionCardButton(string title, string subtitle, string badgeText, string glyph, Color accent, Color idleBg, Color hoverBg)
        {
            Text = title;
            _subtitle = subtitle;
            _badgeText = badgeText;
            _glyph = glyph;
            _accent = accent;
            _idleBg = idleBg;
            _hoverBg = hoverBg;
            FlatStyle = FlatStyle.Flat;
            FlatAppearance.BorderSize = 0;
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }

        protected override void OnMouseEnter(EventArgs e) { _hovered = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hovered = false; Invalidate(); base.OnMouseLeave(e); }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;

            Color pbg = Parent != null ? Parent.BackColor : Theme.BgCanvas;
            using (SolidBrush clr = new SolidBrush(pbg)) g.FillRectangle(clr, ClientRectangle);

            Rectangle rect = new Rectangle(1, 1, Width - 3, Height - 3);
            using (GraphicsPath path = Theme.RoundedRect(rect, 12))
            using (SolidBrush fill = new SolidBrush(_hovered ? _hoverBg : _idleBg))
            using (Pen border = new Pen(_hovered ? _accent : Color.FromArgb(130, _accent), _hovered ? 1.6f : 1.1f))
            {
                g.FillPath(fill, path);
                g.DrawPath(border, path);
            }

            // Left icon badge
            Rectangle iconRect = new Rectangle(14, (Height - 38) / 2, 38, 38);
            using (GraphicsPath ip = Theme.RoundedRect(iconRect, 9))
            using (SolidBrush ib = new SolidBrush(Color.FromArgb(40, _accent)))
            using (Font gf = new Font("Segoe UI Symbol", 14f, FontStyle.Regular))
            using (SolidBrush gb = new SolidBrush(_accent))
            using (StringFormat sf = new StringFormat())
            {
                g.FillPath(ib, ip);
                sf.Alignment = StringAlignment.Center;
                sf.LineAlignment = StringAlignment.Center;
                g.DrawString(_glyph, gf, gb, iconRect, sf);
            }

            // Title & subtitle
            using (Font tf = new Font("Segoe UI Semibold", 10.5f, FontStyle.Bold))
            using (Font subf = new Font("Segoe UI", 8.5f, FontStyle.Regular))
            using (SolidBrush tb = new SolidBrush(Theme.TextPrimary))
            using (SolidBrush sb = new SolidBrush(Theme.TextSecondary))
            {
                g.DrawString(Text, tf, tb, new PointF(64, 13));
                g.DrawString(_subtitle, subf, sb, new PointF(64, 37));
            }

            // Right pill badge
            if (!string.IsNullOrEmpty(_badgeText))
            {
                using (Font bf = new Font("Segoe UI Semibold", 7.2f, FontStyle.Bold))
                {
                    SizeF sz = g.MeasureString(_badgeText, bf);
                    int pw = (int)sz.Width + 14;
                    int ph = 20;
                    Rectangle pr = new Rectangle(Width - pw - 16, 12, pw, ph);
                    using (GraphicsPath pp = Theme.RoundedRect(pr, 9))
                    using (SolidBrush pfill = new SolidBrush(Color.FromArgb(45, _accent)))
                    using (SolidBrush ptext = new SolidBrush(_accent))
                    using (StringFormat sf = new StringFormat())
                    {
                        g.FillPath(pfill, pp);
                        sf.Alignment = StringAlignment.Center;
                        sf.LineAlignment = StringAlignment.Center;
                        g.DrawString(_badgeText, bf, ptext, pr, sf);
                    }
                }
            }
        }
    }

    internal sealed class ModernToggleSwitch : Control
    {
        private bool _checked;
        public event EventHandler CheckedChanged;

        public bool Checked
        {
            get { return _checked; }
            set
            {
                if (_checked != value)
                {
                    _checked = value;
                    Invalidate();
                    if (CheckedChanged != null) CheckedChanged(this, EventArgs.Empty);
                }
            }
        }

        public ModernToggleSwitch()
        {
            Size = new Size(44, 22);
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }

        protected override void OnClick(EventArgs e)
        {
            Checked = !Checked;
            base.OnClick(e);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            Color pbg = Parent != null ? Parent.BackColor : Theme.BgCard;
            using (SolidBrush clr = new SolidBrush(pbg)) g.FillRectangle(clr, ClientRectangle);

            Rectangle track = new Rectangle(1, 1, Width - 3, Height - 3);
            using (GraphicsPath path = Theme.RoundedRect(track, (Height - 3) / 2))
            using (SolidBrush fill = new SolidBrush(_checked ? Theme.Cyan : Color.FromArgb(51, 65, 85)))
            {
                g.FillPath(fill, path);
            }

            int d = Height - 7;
            int tx = _checked ? (Width - d - 4) : 3;
            using (SolidBrush thumb = new SolidBrush(Color.White))
            {
                g.FillEllipse(thumb, tx, 3, d, d);
            }
        }
    }

    internal sealed class ModernSlider : Control
    {
        private double _min;
        private double _max;
        private double _step;
        private double _value;
        private string _format;
        private bool _dragging;

        public event EventHandler ValueChanged;

        public double Value
        {
            get { return _value; }
            set
            {
                double clamped = Math.Max(_min, Math.Min(_max, value));
                if (_step > 0) clamped = Math.Round((clamped - _min) / _step) * _step + _min;
                clamped = Math.Max(_min, Math.Min(_max, clamped));
                if (Math.Abs(_value - clamped) > 0.0001)
                {
                    _value = clamped;
                    Invalidate();
                    if (ValueChanged != null) ValueChanged(this, EventArgs.Empty);
                }
            }
        }

        public ModernSlider(double min, double max, double step, double initial, string format)
        {
            _min = min;
            _max = max;
            _step = step;
            _value = initial;
            _format = format;
            Size = new Size(270, 28);
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }

        private Rectangle TrackRect
        {
            get { return new Rectangle(8, Height / 2 - 2, Width - 74, 5); }
        }

        private void UpdateFromMouse(int mx)
        {
            Rectangle tr = TrackRect;
            double ratio = (double)(mx - tr.Left) / Math.Max(1, tr.Width);
            ratio = Math.Max(0.0, Math.Min(1.0, ratio));
            Value = _min + ratio * (_max - _min);
        }

        protected override void OnMouseDown(MouseEventArgs e)
        {
            if (e.Button == MouseButtons.Left)
            {
                _dragging = true;
                UpdateFromMouse(e.X);
            }
            base.OnMouseDown(e);
        }

        protected override void OnMouseMove(MouseEventArgs e)
        {
            if (_dragging) UpdateFromMouse(e.X);
            base.OnMouseMove(e);
        }

        protected override void OnMouseUp(MouseEventArgs e)
        {
            _dragging = false;
            base.OnMouseUp(e);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;

            Color pbg = Parent != null ? Parent.BackColor : Theme.BgCard;
            using (SolidBrush clr = new SolidBrush(pbg)) g.FillRectangle(clr, ClientRectangle);

            Rectangle tr = TrackRect;
            double ratio = (_max > _min) ? (_value - _min) / (_max - _min) : 0.0;
            int fillW = Math.Max(4, (int)(tr.Width * ratio));

            using (GraphicsPath tp = Theme.RoundedRect(tr, 2))
            using (SolidBrush bg = new SolidBrush(Color.FromArgb(45, 58, 82)))
            {
                g.FillPath(bg, tp);
            }

            Rectangle fr = new Rectangle(tr.X, tr.Y, fillW, tr.Height);
            using (GraphicsPath fp = Theme.RoundedRect(fr, 2))
            using (SolidBrush fb = new SolidBrush(Enabled ? Theme.CyanBright : Theme.TextMuted))
            {
                g.FillPath(fb, fp);
            }

            int kx = tr.X + (int)(tr.Width * ratio);
            int ky = tr.Y + tr.Height / 2;
            using (SolidBrush halo = new SolidBrush(Color.FromArgb(65, Theme.CyanBright)))
            using (SolidBrush knob = new SolidBrush(Enabled ? Color.White : Theme.TextMuted))
            {
                g.FillEllipse(halo, kx - 10, ky - 10, 20, 20);
                g.FillEllipse(knob, kx - 7, ky - 7, 14, 14);
            }

            // Right value pill
            Rectangle vr = new Rectangle(Width - 56, 3, 54, Height - 6);
            string valText = string.Format(CultureInfo.InvariantCulture, _format, _value);
            using (GraphicsPath vp = Theme.RoundedRect(vr, 6))
            using (SolidBrush vb = new SolidBrush(Theme.BgInput))
            using (Pen vpen = new Pen(Theme.BorderSubtle, 1f))
            using (Font vf = new Font("Consolas", 8.5f, FontStyle.Bold))
            using (SolidBrush vt = new SolidBrush(Enabled ? Theme.CyanLight : Theme.TextMuted))
            using (StringFormat sf = new StringFormat())
            {
                g.FillPath(vb, vp);
                g.DrawPath(vpen, vp);
                sf.Alignment = StringAlignment.Center;
                sf.LineAlignment = StringAlignment.Center;
                g.DrawString(valText, vf, vt, vr, sf);
            }
        }
    }

    internal sealed class DarkComboBox : ComboBox
    {
        public DarkComboBox()
        {
            DropDownStyle = ComboBoxStyle.DropDownList;
            DrawMode = DrawMode.OwnerDrawFixed;
            FlatStyle = FlatStyle.Flat;
            BackColor = Theme.BgInput;
            ForeColor = Theme.TextPrimary;
            Font = new Font("Segoe UI", 9.2f, FontStyle.Regular);
            ItemHeight = 22;
        }

        protected override void OnDrawItem(DrawItemEventArgs e)
        {
            if (e.Index < 0) return;
            bool selected = (e.State & DrawItemState.Selected) == DrawItemState.Selected;
            Color bg = selected ? Theme.BgCardHover : Theme.BgInput;
            using (SolidBrush b = new SolidBrush(bg)) e.Graphics.FillRectangle(b, e.Bounds);
            string txt = GetItemText(Items[e.Index]);
            using (SolidBrush tb = new SolidBrush(selected ? Theme.CyanLight : Theme.TextPrimary))
            using (StringFormat sf = new StringFormat())
            {
                sf.LineAlignment = StringAlignment.Center;
                Rectangle r = new Rectangle(e.Bounds.X + 8, e.Bounds.Y, e.Bounds.Width - 12, e.Bounds.Height);
                e.Graphics.DrawString(txt, Font, tb, r, sf);
            }
        }
    }

    internal sealed class DarkColorTable : ProfessionalColorTable
    {
        public override Color MenuItemSelected { get { return Theme.BgCardHover; } }
        public override Color MenuItemBorder { get { return Theme.CyanBright; } }
        public override Color ToolStripDropDownBackground { get { return Theme.BgRail; } }
        public override Color ImageMarginGradientBegin { get { return Theme.BgRail; } }
        public override Color ImageMarginGradientMiddle { get { return Theme.BgRail; } }
        public override Color ImageMarginGradientEnd { get { return Theme.BgRail; } }
        public override Color SeparatorDark { get { return Theme.BorderSubtle; } }
        public override Color MenuBorder { get { return Theme.BorderSubtle; } }
    }

    // =========================================================================
    // Window A: Modern Animated Windows 11 Startup Confirmation Popup
    // =========================================================================

    internal sealed class StartupPromptForm : Form
    {
        private readonly string _projectDir;
        private JarvisConfig _config;
        private Label _summaryLabel;
        private ActionCardButton _btnWake;
        private ModernToggleSwitch _startupToggle;

        public LaunchChoice Choice { get; private set; }
        public JarvisConfig CurrentConfig { get { return _config; } }

        public StartupPromptForm(string projectDir, JarvisConfig config)
        {
            _projectDir = projectDir;
            _config = config.Clone();
            Choice = LaunchChoice.Cancel;

            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            TopMost = true;
            ShowInTaskbar = true;
            BackColor = Theme.BgCanvas;
            ForeColor = Theme.TextPrimary;
            ClientSize = new Size(484, 384);
            Text = "Jarvis — Démarrage";
            KeyPreview = true;
            DoubleBuffered = true;

            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            BuildUi();
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            NativeMethods.ApplyWin11DarkChrome(Handle);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            using (LinearGradientBrush accent = new LinearGradientBrush(
                new Rectangle(0, 0, Width, 3), Theme.Cyan, Theme.Indigo, 0f))
            {
                e.Graphics.FillRectangle(accent, 0, 0, Width, 3);
            }
        }

        private void RefreshSummary()
        {
            if (_summaryLabel != null)
            {
                _summaryLabel.Text = string.Format(
                    "Voix {0}  •  VAD {1:0.00}  •  Vision {2}  •  {3}",
                    _config.Voice,
                    _config.VadThreshold,
                    _config.EnableScreenVision ? "ON" : "OFF",
                    _config.Hotkey.ToUpperInvariant());
            }
            if (_startupToggle != null && _startupToggle.Checked != _config.StartupEnabled)
            {
                _startupToggle.Checked = _config.StartupEnabled;
            }
        }

        private void BuildUi()
        {
            Panel topBar = new Panel();
            topBar.Bounds = new Rectangle(0, 3, Width, 42);
            topBar.BackColor = Theme.BgRail;
            topBar.MouseDown += (s, e) => { if (e.Button == MouseButtons.Left) NativeMethods.DragWindow(this); };

            Label brand = new Label();
            brand.Text = "●  JARVIS  •  WINDOWS 11";
            brand.Font = new Font("Segoe UI Semibold", 8.2f, FontStyle.Bold);
            brand.ForeColor = Theme.CyanBright;
            brand.AutoSize = true;
            brand.Location = new Point(22, 13);
            brand.MouseDown += (s, e) => { if (e.Button == MouseButtons.Left) NativeMethods.DragWindow(this); };
            topBar.Controls.Add(brand);

            FlatPillButton btnSettings = new FlatPillButton(
                "⚙  Paramètres", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextPrimary, 7);
            btnSettings.Bounds = new Rectangle(332, 7, 104, 28);
            btnSettings.Click += (s, e) =>
            {
                using (JarvisSettingsForm sf = new JarvisSettingsForm(_projectDir, _config, null))
                {
                    sf.TopMost = true;
                    if (sf.ShowDialog(this) == DialogResult.OK)
                    {
                        _config = sf.EditedConfig.Clone();
                        RefreshSummary();
                    }
                }
            };
            topBar.Controls.Add(btnSettings);

            FlatPillButton btnClose = new FlatPillButton(
                "✕", Color.Transparent, Theme.Red, Color.Transparent, Theme.TextSecondary, 6);
            btnClose.Bounds = new Rectangle(444, 7, 28, 28);
            btnClose.Click += (s, e) => { Choice = LaunchChoice.Cancel; Close(); };
            topBar.Controls.Add(btnClose);
            Controls.Add(topBar);

            // Hero section
            PulsingOrbControl orb = new PulsingOrbControl();
            orb.Bounds = new Rectangle(24, 62, 64, 64);
            Controls.Add(orb);

            Label title = new Label();
            title.Text = "Activer Jarvis maintenant ?";
            title.Font = new Font("Segoe UI Semibold", 15.5f, FontStyle.Bold);
            title.ForeColor = Theme.TextPrimary;
            title.AutoSize = true;
            title.Location = new Point(102, 63);
            Controls.Add(title);

            Label subtitle = new Label();
            subtitle.Text = "Assistant vocal Gemini 4 Live + contrôle PC natif UpDive";
            subtitle.Font = new Font("Segoe UI", 9.0f, FontStyle.Regular);
            subtitle.ForeColor = Theme.TextSecondary;
            subtitle.AutoSize = true;
            subtitle.Location = new Point(104, 93);
            Controls.Add(subtitle);

            _summaryLabel = new Label();
            _summaryLabel.Font = new Font("Segoe UI", 8.2f, FontStyle.Regular);
            _summaryLabel.ForeColor = Theme.TextMuted;
            _summaryLabel.AutoSize = true;
            _summaryLabel.Location = new Point(104, 114);
            Controls.Add(_summaryLabel);

            // Mode Cards
            _btnWake = new ActionCardButton(
                "Activer Jarvis  (« Hey Jarvis »)",
                "Veille Silero VAD ultra-fiable + raccourci clavier",
                "RECOMMANDÉ",
                "◎",
                Theme.CyanBright,
                Color.FromArgb(14, 34, 56),
                Color.FromArgb(20, 49, 82));
            _btnWake.Bounds = new Rectangle(24, 148, 436, 70);
            _btnWake.Click += (s, e) => { Choice = LaunchChoice.WakeWord; DialogResult = DialogResult.OK; Close(); };
            Controls.Add(_btnWake);

            ActionCardButton btnAlways = new ActionCardButton(
                "Mode Always-Live  (Écoute continue)",
                "Micro ouvert en direct sans mot d'activation",
                "CONTINU",
                "◈",
                Theme.IndigoBright,
                Color.FromArgb(23, 29, 53),
                Color.FromArgb(34, 43, 77));
            btnAlways.Bounds = new Rectangle(24, 230, 436, 70);
            btnAlways.Click += (s, e) => { Choice = LaunchChoice.AlwaysLive; DialogResult = DialogResult.OK; Close(); };
            Controls.Add(btnAlways);

            // Footer
            Panel footer = new Panel();
            footer.Bounds = new Rectangle(0, 320, Width, 64);
            footer.BackColor = Theme.BgRail;

            _startupToggle = new ModernToggleSwitch();
            _startupToggle.Location = new Point(24, 21);
            _startupToggle.Checked = _config.StartupEnabled;
            _startupToggle.CheckedChanged += (s, e) =>
            {
                _config.StartupEnabled = _startupToggle.Checked;
                ConfigStore.Save(_config);
                ConfigStore.SyncStartupShortcut(_config, _projectDir);
            };
            footer.Controls.Add(_startupToggle);

            Label lblStartup = new Label();
            lblStartup.Text = "Afficher au démarrage Windows";
            lblStartup.Font = new Font("Segoe UI", 8.8f, FontStyle.Regular);
            lblStartup.ForeColor = Theme.TextSecondary;
            lblStartup.AutoSize = true;
            lblStartup.Location = new Point(76, 23);
            footer.Controls.Add(lblStartup);

            FlatPillButton btnLater = new FlatPillButton(
                "Plus tard (Esc)", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextSecondary, 8);
            btnLater.Bounds = new Rectangle(314, 14, 146, 36);
            btnLater.Click += (s, e) => { Choice = LaunchChoice.Cancel; DialogResult = DialogResult.Cancel; Close(); };
            footer.Controls.Add(btnLater);
            Controls.Add(footer);

            AcceptButton = _btnWake;
            CancelButton = btnLater;
            RefreshSummary();
        }
    }

    // =========================================================================
    // Window B: Full 4-Tab Settings & Dashboard Window
    // =========================================================================

    internal sealed class JarvisSettingsForm : Form
    {
        private readonly string _projectDir;
        private readonly JarvisTrayContext _tray; // null when opened standalone/from startup popup
        private JarvisConfig _cfg;

        private readonly List<FlatPillButton> _navButtons = new List<FlatPillButton>();
        private readonly List<Panel> _pages = new List<Panel>();

        private Label _statusPill;
        private Label _dirtyLabel;
        private RichTextBox _logBox;
        private ModernToggleSwitch _autoScrollToggle;
        private System.Windows.Forms.Timer _logTimer;
        private long _lastLogVersion = -1;

        // Controls bound to config
        private ModernToggleSwitch _swStartup;
        private DarkComboBox _cbStartupBehavior;
        private ModernSlider _slStartupDelay;
        private DarkComboBox _cbDefaultMode;
        private ModernToggleSwitch _swConsole;

        private DarkComboBox _cbVoice;
        private DarkComboBox _cbWakeWord;
        private TextBox _tbHotkey;
        private TextBox _tbModel;
        private ModernSlider _slWakeThreshold;
        private ModernSlider _slVadThreshold;
        private ModernSlider _slPatience;
        private ModernSlider _slCooldown;
        private ModernToggleSwitch _swEchoGate;
        private ModernToggleSwitch _swChimes;

        private ModernToggleSwitch _swPcControl;
        private ModernToggleSwitch _swOverlay;
        private ModernToggleSwitch _swConfirmDestructive;
        private ModernToggleSwitch _swScreenVision;
        private DarkComboBox _cbVisionMode;
        private ModernSlider _slScreenFps;
        private ModernToggleSwitch _swHudEnabled;
        private DarkComboBox _cbHudMonitor;
        private DarkComboBox _cbHudCorner;
        private ModernSlider _slHudOpacity;
        private ModernSlider _slHudCardOpacity;
        private ModernSlider _slHudFontScale;
        private ModernToggleSwitch _swHudAcrylic;
        private TextBox _tbPerplexityKey;
        private TextBox _tbFirecrawlKey;

        public JarvisConfig EditedConfig { get { return _cfg; } }

        public JarvisSettingsForm(string projectDir, JarvisConfig config, JarvisTrayContext tray)
        {
            _projectDir = projectDir;
            _tray = tray;
            _cfg = config.Clone();

            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Theme.BgCanvas;
            ForeColor = Theme.TextPrimary;
            ClientSize = new Size(800, 560);
            Text = "Jarvis — Paramètres & Tableau de bord";
            DoubleBuffered = true;

            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            BuildUi();
            LoadConfigIntoControls();
            SelectTab(0);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            NativeMethods.ApplyWin11DarkChrome(Handle);
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            if (_logTimer != null)
            {
                _logTimer.Stop();
                _logTimer.Dispose();
                _logTimer = null;
            }
            base.OnFormClosed(e);
        }

        private void MarkDirty()
        {
            if (_dirtyLabel != null) _dirtyLabel.Visible = true;
        }

        private void BuildUi()
        {
            // 1. Custom Draggable Titlebar
            Panel titleBar = new Panel();
            titleBar.Bounds = new Rectangle(0, 0, Width, 48);
            titleBar.BackColor = Theme.BgRail;
            titleBar.MouseDown += (s, e) => { if (e.Button == MouseButtons.Left) NativeMethods.DragWindow(this); };

            PulsingOrbControl miniOrb = new PulsingOrbControl();
            miniOrb.Bounds = new Rectangle(14, 10, 28, 28);
            titleBar.Controls.Add(miniOrb);

            Label lblTitle = new Label();
            lblTitle.Text = "Jarvis  —  Paramètres & Tableau de bord";
            lblTitle.Font = new Font("Segoe UI Semibold", 10.5f, FontStyle.Bold);
            lblTitle.ForeColor = Theme.TextPrimary;
            lblTitle.AutoSize = true;
            lblTitle.Location = new Point(50, 14);
            lblTitle.MouseDown += (s, e) => { if (e.Button == MouseButtons.Left) NativeMethods.DragWindow(this); };
            titleBar.Controls.Add(lblTitle);

            _statusPill = new Label();
            _statusPill.Font = new Font("Segoe UI Semibold", 8.5f, FontStyle.Bold);
            _statusPill.AutoSize = true;
            _statusPill.Location = new Point(520, 16);
            UpdateStatusPill();
            titleBar.Controls.Add(_statusPill);

            FlatPillButton btnMin = new FlatPillButton("─", Color.Transparent, Theme.BgCardHover, Color.Transparent, Theme.TextSecondary, 6);
            btnMin.Bounds = new Rectangle(724, 10, 28, 28);
            btnMin.Click += (s, e) => { WindowState = FormWindowState.Minimized; };
            titleBar.Controls.Add(btnMin);

            FlatPillButton btnX = new FlatPillButton("✕", Color.Transparent, Theme.Red, Color.Transparent, Theme.TextSecondary, 6);
            btnX.Bounds = new Rectangle(758, 10, 28, 28);
            btnX.Click += (s, e) => { DialogResult = DialogResult.Cancel; Close(); };
            titleBar.Controls.Add(btnX);
            Controls.Add(titleBar);

            // 2. Left Sidebar Rail
            Panel rail = new Panel();
            rail.Bounds = new Rectangle(0, 48, 200, 452);
            rail.BackColor = Theme.BgRail;
            rail.Paint += (s, e) =>
            {
                using (Pen p = new Pen(Theme.BorderSubtle, 1f))
                    e.Graphics.DrawLine(p, rail.Width - 1, 0, rail.Width - 1, rail.Height);
            };

            string[] navLabels = new string[]
            {
                "Général & Démarrage",
                "Voix & Détection",
                "Contrôle PC & Vision",
                "Logs en direct"
            };
            for (int i = 0; i < navLabels.Length; i++)
            {
                int idx = i;
                FlatPillButton nb = new FlatPillButton(navLabels[i], Theme.BgRail, Theme.BgCardHover, Color.Transparent, Theme.TextSecondary, 8);
                nb.Bounds = new Rectangle(12, 16 + i * 48, 174, 40);
                nb.Click += (s, e) => { SelectTab(idx); };
                rail.Controls.Add(nb);
                _navButtons.Add(nb);
            }

            FlatPillButton btnOpenCfg = new FlatPillButton(
                "Ouvrir config.json", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextSecondary, 7);
            btnOpenCfg.Bounds = new Rectangle(14, 400, 170, 32);
            btnOpenCfg.Click += (s, e) =>
            {
                try { Process.Start("notepad.exe", ConfigStore.ConfigPath); } catch { }
            };
            rail.Controls.Add(btnOpenCfg);
            Controls.Add(rail);

            // 3. Content Pages
            _pages.Add(BuildGeneralPage());
            _pages.Add(BuildVoicePage());
            _pages.Add(BuildPcVisionPage());
            _pages.Add(BuildLogsPage());
            foreach (Panel p in _pages)
            {
                p.Bounds = new Rectangle(200, 48, 600, 452);
                p.BackColor = Theme.BgCanvas;
                p.AutoScroll = true;
                p.Visible = false;
                Controls.Add(p);
            }

            // 4. Bottom Action Bar
            Panel footer = new Panel();
            footer.Bounds = new Rectangle(0, 500, Width, 60);
            footer.BackColor = Theme.BgRail;
            footer.Paint += (s, e) =>
            {
                using (Pen p = new Pen(Theme.BorderSubtle, 1f))
                    e.Graphics.DrawLine(p, 0, 0, footer.Width, 0);
            };

            FlatPillButton btnReset = new FlatPillButton("Réinitialiser", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextSecondary, 8);
            btnReset.Bounds = new Rectangle(16, 13, 114, 34);
            btnReset.Click += (s, e) =>
            {
                _cfg.ApplyDefaults();
                LoadConfigIntoControls();
                MarkDirty();
            };
            footer.Controls.Add(btnReset);

            _dirtyLabel = new Label();
            _dirtyLabel.Text = "● Modifications non enregistrées";
            _dirtyLabel.Font = new Font("Segoe UI", 8.5f, FontStyle.Regular);
            _dirtyLabel.ForeColor = Theme.Amber;
            _dirtyLabel.AutoSize = true;
            _dirtyLabel.Location = new Point(142, 22);
            _dirtyLabel.Visible = false;
            footer.Controls.Add(_dirtyLabel);

            FlatPillButton btnCancel = new FlatPillButton("Fermer", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextSecondary, 8);
            btnCancel.Bounds = new Rectangle(438, 13, 94, 34);
            btnCancel.Click += (s, e) => { DialogResult = DialogResult.Cancel; Close(); };
            footer.Controls.Add(btnCancel);

            FlatPillButton btnSave = new FlatPillButton("Enregistrer", Theme.BgCard, Theme.BgCardHover, Theme.Cyan, Theme.CyanLight, 8);
            btnSave.Bounds = new Rectangle(542, 13, 108, 34);
            btnSave.Click += (s, e) => { SaveFromControls(false); };
            footer.Controls.Add(btnSave);

            FlatPillButton btnApply = new FlatPillButton(
                _tray != null ? "Appliquer & Redémarrer" : "Enregistrer & OK",
                Theme.Cyan, Theme.CyanBright, Theme.CyanLight, Color.White, 8);
            btnApply.Bounds = new Rectangle(660, 13, 124, 34);
            btnApply.Click += (s, e) =>
            {
                SaveFromControls(_tray != null);
                DialogResult = DialogResult.OK;
                Close();
            };
            footer.Controls.Add(btnApply);
            Controls.Add(footer);

            _logTimer = new System.Windows.Forms.Timer();
            _logTimer.Interval = 500;
            _logTimer.Tick += (s, e) => { RefreshLogs(); };
        }

        private void UpdateStatusPill()
        {
            if (_statusPill == null) return;
            if (_tray == null)
            {
                _statusPill.Text = "●  Configuration hors-ligne";
                _statusPill.ForeColor = Theme.TextSecondary;
            }
            else if (_tray.IsRunning)
            {
                _statusPill.Text = _tray.IsAlwaysLive ? "●  Actif • Always-Live" : "●  Actif • Veille";
                _statusPill.ForeColor = _tray.IsAlwaysLive ? Theme.IndigoBright : Theme.Green;
            }
            else
            {
                _statusPill.Text = "●  Arrêté";
                _statusPill.ForeColor = Theme.Amber;
            }
        }

        private void SelectTab(int index)
        {
            for (int i = 0; i < _pages.Count; i++)
            {
                _pages[i].Visible = (i == index);
                _navButtons[i].BackColor = (i == index) ? Theme.BgCard : Theme.BgRail;
                _navButtons[i].ForeColor = (i == index) ? Theme.CyanBright : Theme.TextSecondary;
                _navButtons[i].Invalidate();
            }
            if (_logTimer != null)
            {
                if (index == 3) { RefreshLogs(true); _logTimer.Start(); }
                else { _logTimer.Stop(); }
            }
        }

        private Panel CreateCard(Panel parent, string heading, int y, int height)
        {
            Panel card = new Panel();
            card.Bounds = new Rectangle(20, y, 544, height);
            card.BackColor = Theme.BgCard;
            card.Paint += (s, e) =>
            {
                e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                Rectangle r = new Rectangle(0, 0, card.Width - 1, card.Height - 1);
                using (GraphicsPath p = Theme.RoundedRect(r, 10))
                using (Pen pen = new Pen(Theme.BorderSubtle, 1f))
                {
                    e.Graphics.DrawPath(pen, p);
                }
            };
            Label h = new Label();
            h.Text = heading;
            h.Font = new Font("Segoe UI Semibold", 9.8f, FontStyle.Bold);
            h.ForeColor = Theme.CyanLight;
            h.AutoSize = true;
            h.Location = new Point(16, 12);
            card.Controls.Add(h);
            parent.Controls.Add(card);
            return card;
        }

        private void AddRowLabel(Panel card, string title, string hint, int y)
        {
            Label l = new Label();
            l.Text = title;
            l.Font = new Font("Segoe UI Semibold", 9.2f, FontStyle.Bold);
            l.ForeColor = Theme.TextPrimary;
            l.AutoSize = true;
            l.Location = new Point(16, y);
            card.Controls.Add(l);
            if (!string.IsNullOrEmpty(hint))
            {
                Label sub = new Label();
                sub.Text = hint;
                sub.Font = new Font("Segoe UI", 8.0f, FontStyle.Regular);
                sub.ForeColor = Theme.TextMuted;
                sub.AutoSize = true;
                sub.Location = new Point(16, y + 18);
                card.Controls.Add(sub);
            }
        }

        private Panel BuildGeneralPage()
        {
            Panel page = new Panel();

            // Card 1: Live Runtime Control
            Panel c1 = CreateCard(page, "État & Contrôle rapide", 16, 94);
            string apiStatus = !string.IsNullOrEmpty(ResolveApiKey()) ? "GEMINI_API_KEY configurée ✓" : "GEMINI_API_KEY manquante ✕";
            AddRowLabel(c1, "Moteur vocal Jarvis + UpDive", apiStatus, 40);

            FlatPillButton btnToggleMode = new FlatPillButton("Basculer Mode", Theme.BgCardHover, Theme.Indigo, Theme.IndigoBright, Theme.TextPrimary, 7);
            btnToggleMode.Bounds = new Rectangle(292, 42, 114, 32);
            btnToggleMode.Enabled = (_tray != null);
            btnToggleMode.Click += (s, e) => { if (_tray != null) { _tray.ToggleMode(); UpdateStatusPill(); } };
            c1.Controls.Add(btnToggleMode);

            FlatPillButton btnRestart = new FlatPillButton("Redémarrer", Theme.BgCardHover, Theme.Cyan, Theme.CyanBright, Theme.TextPrimary, 7);
            btnRestart.Bounds = new Rectangle(416, 42, 110, 32);
            btnRestart.Enabled = (_tray != null);
            btnRestart.Click += (s, e) => { if (_tray != null) { _tray.RestartChild(); UpdateStatusPill(); } };
            c1.Controls.Add(btnRestart);

            // Card 2: Windows Startup
            Panel c2 = CreateCard(page, "Démarrage de Windows", 124, 174);
            AddRowLabel(c2, "Activer au démarrage de Windows", "Ajoute ou retire le raccourci JarvisStartup.lnk", 42);
            _swStartup = new ModernToggleSwitch();
            _swStartup.Location = new Point(482, 48);
            _swStartup.CheckedChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_swStartup);

            AddRowLabel(c2, "Comportement au démarrage", "Pop-up de confirmation ou lancement direct", 88);
            _cbStartupBehavior = new DarkComboBox();
            _cbStartupBehavior.Bounds = new Rectangle(322, 92, 204, 28);
            _cbStartupBehavior.Items.AddRange(new object[] { "Pop-up de confirmation", "Veille « Hey Jarvis » direct", "Always-Live direct" });
            _cbStartupBehavior.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_cbStartupBehavior);

            AddRowLabel(c2, "Délai au démarrage (secondes)", "Laisse l'audio Windows s'initialiser", 132);
            _slStartupDelay = new ModernSlider(0, 15, 1, 2, "{0:0}s");
            _slStartupDelay.Location = new Point(256, 134);
            _slStartupDelay.ValueChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_slStartupDelay);

            // Card 3: Session Defaults
            Panel c3 = CreateCard(page, "Session & Interface", 312, 122);
            AddRowLabel(c3, "Mode par défaut (double-clic Jarvis.exe)", "Mode utilisé sans argument CLI", 42);
            _cbDefaultMode = new DarkComboBox();
            _cbDefaultMode.Bounds = new Rectangle(322, 46, 204, 28);
            _cbDefaultMode.Items.AddRange(new object[] { "Veille « Hey Jarvis »", "Always-Live continu" });
            _cbDefaultMode.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            c3.Controls.Add(_cbDefaultMode);

            AddRowLabel(c3, "Afficher la fenêtre console Python", "Utile pour déboguer les transcriptions", 84);
            _swConsole = new ModernToggleSwitch();
            _swConsole.Location = new Point(482, 90);
            _swConsole.CheckedChanged += (s, e) => { MarkDirty(); };
            c3.Controls.Add(_swConsole);

            return page;
        }

        private Panel BuildVoicePage()
        {
            Panel page = new Panel();

            // Card 1: Wake Word & Anti-False-Positive Tuning
            Panel c1 = CreateCard(page, "Détection vocale & Anti-faux réveils", 16, 250);

            AddRowLabel(c1, "Mot d'activation & Raccourci", "Modèle ONNX hors-ligne + raccourci global", 40);
            _cbWakeWord = new DarkComboBox();
            _cbWakeWord.Bounds = new Rectangle(256, 44, 136, 28);
            _cbWakeWord.Items.AddRange(new object[] { "hey_jarvis", "alexa", "hey_mycroft" });
            _cbWakeWord.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_cbWakeWord);

            _tbHotkey = new TextBox();
            _tbHotkey.Bounds = new Rectangle(402, 45, 124, 26);
            _tbHotkey.BackColor = Theme.BgInput;
            _tbHotkey.ForeColor = Theme.TextPrimary;
            _tbHotkey.BorderStyle = BorderStyle.FixedSingle;
            _tbHotkey.Font = new Font("Consolas", 9.2f);
            _tbHotkey.TextChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_tbHotkey);

            AddRowLabel(c1, "Seuil du mot-clé (plus haut = plus strict)", "Défaut 0.55 — augmente si faux réveils", 86);
            _slWakeThreshold = new ModernSlider(0.25, 0.85, 0.05, 0.55, "{0:0.00}");
            _slWakeThreshold.Location = new Point(256, 88);
            _slWakeThreshold.ValueChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_slWakeThreshold);

            AddRowLabel(c1, "Filtre voix humaine (Silero VAD)", "Bloque bruits/musique (0 = désactivé)", 128);
            _slVadThreshold = new ModernSlider(0.0, 0.85, 0.05, 0.35, "{0:0.00}");
            _slVadThreshold.Location = new Point(256, 130);
            _slVadThreshold.ValueChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_slVadThreshold);

            AddRowLabel(c1, "Confirmation multi-trames (Patience)", "2 trames = 160ms, élimine les pics isolés", 170);
            _slPatience = new ModernSlider(1, 4, 1, 2, "{0:0} tr");
            _slPatience.Location = new Point(256, 172);
            _slPatience.ValueChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_slPatience);

            AddRowLabel(c1, "Cooldown après « Bye » / mise en veille", "Empêche toute réactivation automatique", 210);
            _slCooldown = new ModernSlider(1.0, 8.0, 0.5, 3.0, "{0:0.0}s");
            _slCooldown.Location = new Point(256, 212);
            _slCooldown.ValueChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_slCooldown);

            // Card 2: Gemini Live Voice & Echo
            Panel c2 = CreateCard(page, "Voix Gemini 4 Live & Audio", 280, 174);
            AddRowLabel(c2, "Voix française posée & Modèle", "fr-fr-assistant-2 = grave, calme & naturel", 40);
            _cbVoice = new DarkComboBox();
            _cbVoice.Bounds = new Rectangle(256, 44, 152, 28);
            _cbVoice.Items.AddRange(new object[]
            {
                "fr-fr-assistant-2",
                "fr-fr-concierge-11",
                "fr-fr-advisor-2",
                "fr-fr-advisor-8",
                "fr-fr-assistant-9",
                "Algieba",
                "Charon",
                "Enceladus",
                "Orus",
                "Aoede",
                "Kore",
                "Puck"
            });
            _cbVoice.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_cbVoice);

            _tbModel = new TextBox();
            _tbModel.Bounds = new Rectangle(416, 45, 110, 26);
            _tbModel.BackColor = Theme.BgInput;
            _tbModel.ForeColor = Theme.TextPrimary;
            _tbModel.BorderStyle = BorderStyle.FixedSingle;
            _tbModel.Font = new Font("Consolas", 9.0f);
            _tbModel.TextChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_tbModel);

            AddRowLabel(c2, "Anti-écho haut-parleurs PC portable", "Recommandé sans casque ; désactive au casque", 88);
            _swEchoGate = new ModernToggleSwitch();
            _swEchoGate.Location = new Point(482, 94);
            _swEchoGate.CheckedChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_swEchoGate);

            AddRowLabel(c2, "Bips sonores (réveil / veille / STOP)", "Confirmation acoustique instantanée", 132);
            _swChimes = new ModernToggleSwitch();
            _swChimes.Location = new Point(482, 138);
            _swChimes.CheckedChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_swChimes);

            return page;
        }

        private Panel BuildPcVisionPage()
        {
            Panel page = new Panel();

            Panel c1 = CreateCard(page, "Contrôle PC Natif & Sécurité", 16, 174);
            AddRowLabel(c1, "Activer le contrôle PC & Majordome (20 APIs)", "Son, PDF, UI, HUD, Majordome, Swarm, fenêtres", 42);
            _swPcControl = new ModernToggleSwitch();
            _swPcControl.Location = new Point(482, 48);
            _swPcControl.CheckedChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_swPcControl);

            AddRowLabel(c1, "Overlay visuel UpDive (bordure & curseur IA)", "Annotations et bouton STOP flottant", 88);
            _swOverlay = new ModernToggleSwitch();
            _swOverlay.Location = new Point(482, 94);
            _swOverlay.CheckedChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_swOverlay);

            AddRowLabel(c1, "Confirmation orale avant action irréversible", "Suppression, envoi mail/message, achat, sécurité", 134);
            _swConfirmDestructive = new ModernToggleSwitch();
            _swConfirmDestructive.Location = new Point(482, 140);
            _swConfirmDestructive.CheckedChanged += (s, e) => { MarkDirty(); };
            c1.Controls.Add(_swConfirmDestructive);

            Panel c2 = CreateCard(page, "Vision Écran Ultra-Éco & Économie Tokens", 204, 174);
            AddRowLabel(c2, "Analyse écran intelligente (ROI + dHash64)", "0 token vidéo en silence, image nette à la parole (-90%)", 42);
            _swScreenVision = new ModernToggleSwitch();
            _swScreenVision.Location = new Point(482, 48);
            _swScreenVision.CheckedChanged += (s, e) =>
            {
                bool en = _swScreenVision.Checked;
                if (_cbVisionMode != null) _cbVisionMode.Enabled = en;
                if (_slScreenFps != null) _slScreenFps.Enabled = en && (_cbVisionMode == null || _cbVisionMode.SelectedIndex == 2);
                MarkDirty();
            };
            c2.Controls.Add(_swScreenVision);

            AddRowLabel(c2, "Stratégie d'économie de tokens vidéo", "Parole (recommandé), À la demande (0 continu), ou Continu", 88);
            _cbVisionMode = new DarkComboBox();
            _cbVisionMode.Bounds = new Rectangle(306, 92, 220, 28);
            _cbVisionMode.Items.AddRange(new object[] { "Parole uniquement (Ultra-Éco)", "À la demande (0 token continu)", "Continu Éco (dHash64)" });
            _cbVisionMode.SelectedIndexChanged += (s, e) =>
            {
                if (_slScreenFps != null) _slScreenFps.Enabled = _swScreenVision.Checked && _cbVisionMode.SelectedIndex == 2;
                MarkDirty();
            };
            c2.Controls.Add(_cbVisionMode);

            AddRowLabel(c2, "Fréquence en mode Continu Éco (FPS)", "Ignoré en mode Parole / À la demande (0 FPS en silence)", 132);
            _slScreenFps = new ModernSlider(0.2, 2.0, 0.1, 0.5, "{0:0.0} fps");
            _slScreenFps.Location = new Point(256, 134);
            _slScreenFps.ValueChanged += (s, e) => { MarkDirty(); };
            c2.Controls.Add(_slScreenFps);

            Panel cHud = CreateCard(page, "HUD Modulaire Jarvis (Fenêtres Translucides & LaTeX)", 392, 344);
            AddRowLabel(cHud, "Afficher le HUD modulaire permanent", "Fenêtres déplaçables, LaTeX vectoriel & bouton Paint", 42);
            _swHudEnabled = new ModernToggleSwitch();
            _swHudEnabled.Location = new Point(482, 48);
            _swHudEnabled.CheckedChanged += (s, e) =>
            {
                bool en = _swHudEnabled.Checked;
                if (_cbHudMonitor != null) _cbHudMonitor.Enabled = en;
                if (_cbHudCorner != null) _cbHudCorner.Enabled = en;
                if (_slHudOpacity != null) _slHudOpacity.Enabled = en;
                if (_slHudCardOpacity != null) _slHudCardOpacity.Enabled = en;
                if (_slHudFontScale != null) _slHudFontScale.Enabled = en;
                if (_swHudAcrylic != null) _swHudAcrylic.Enabled = en;
                MarkDirty();
            };
            cHud.Controls.Add(_swHudEnabled);

            AddRowLabel(cHud, "Écran d'affichage du HUD", "primary, left, right, top, bottom ou numéro 1..3", 86);
            _cbHudMonitor = new DarkComboBox();
            _cbHudMonitor.Bounds = new Rectangle(356, 90, 170, 28);
            _cbHudMonitor.Items.AddRange(new object[] { "primary", "left", "right", "top", "bottom", "1", "2", "3" });
            _cbHudMonitor.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_cbHudMonitor);

            AddRowLabel(cHud, "Coin d'ancrage du HUD", "Coin initial (déplaçable librement à la souris)", 128);
            _cbHudCorner = new DarkComboBox();
            _cbHudCorner.Bounds = new Rectangle(356, 132, 170, 28);
            _cbHudCorner.Items.AddRange(new object[] { "top_right", "top_left", "bottom_right", "bottom_left" });
            _cbHudCorner.SelectedIndexChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_cbHudCorner);

            AddRowLabel(cHud, "Opacité de la pilule HUD", "35% à 100% (recommandé : 80%)", 168);
            _slHudOpacity = new ModernSlider(0.35, 1.00, 0.05, 0.80, "{0:P0}");
            _slHudOpacity.Location = new Point(256, 170);
            _slHudOpacity.ValueChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_slHudOpacity);

            AddRowLabel(cHud, "Translucidité des cartes (voir à travers)", "25% très transparent à 96% opaque (défaut : 60%)", 210);
            _slHudCardOpacity = new ModernSlider(0.25, 0.96, 0.05, 0.60, "{0:P0}");
            _slHudCardOpacity.Location = new Point(256, 212);
            _slHudCardOpacity.ValueChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_slHudCardOpacity);

            AddRowLabel(cHud, "Taille du texte & formules LaTeX", "Modifiable aussi à la voix (« écris plus grand »)", 252);
            _slHudFontScale = new ModernSlider(0.75, 2.40, 0.05, 1.15, "{0:0.00}x");
            _slHudFontScale.Location = new Point(256, 254);
            _slHudFontScale.ValueChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_slHudFontScale);

            AddRowLabel(cHud, "Flou Acrylic Windows 11 par défaut", "Verre dépoli natif (aussi commutable par carte ✦)", 294);
            _swHudAcrylic = new ModernToggleSwitch();
            _swHudAcrylic.Location = new Point(482, 300);
            _swHudAcrylic.CheckedChanged += (s, e) => { MarkDirty(); };
            cHud.Controls.Add(_swHudAcrylic);

            Panel c3 = CreateCard(page, "Clés API Web (Perplexity & Firecrawl — optionnelles)", 750, 126);
            AddRowLabel(c3, "Perplexity API Key (Sonar)", "Repli auto sur DuckDuckGo + Swarm gratuit si vide", 40);
            _tbPerplexityKey = new TextBox();
            _tbPerplexityKey.Bounds = new Rectangle(256, 44, 270, 26);
            _tbPerplexityKey.BackColor = Theme.BgInput;
            _tbPerplexityKey.ForeColor = Theme.TextPrimary;
            _tbPerplexityKey.BorderStyle = BorderStyle.FixedSingle;
            _tbPerplexityKey.UseSystemPasswordChar = true;
            _tbPerplexityKey.Font = new Font("Consolas", 8.8f);
            _tbPerplexityKey.TextChanged += (s, e) => { MarkDirty(); };
            c3.Controls.Add(_tbPerplexityKey);

            AddRowLabel(c3, "Firecrawl API Key (Markdown)", "Repli auto sur Playwright local gratuit si vide", 84);
            _tbFirecrawlKey = new TextBox();
            _tbFirecrawlKey.Bounds = new Rectangle(256, 88, 270, 26);
            _tbFirecrawlKey.BackColor = Theme.BgInput;
            _tbFirecrawlKey.ForeColor = Theme.TextPrimary;
            _tbFirecrawlKey.BorderStyle = BorderStyle.FixedSingle;
            _tbFirecrawlKey.UseSystemPasswordChar = true;
            _tbFirecrawlKey.Font = new Font("Consolas", 8.8f);
            _tbFirecrawlKey.TextChanged += (s, e) => { MarkDirty(); };
            c3.Controls.Add(_tbFirecrawlKey);

            Panel spacer = new Panel();
            spacer.Bounds = new Rectangle(0, 888, 10, 16);
            spacer.BackColor = Color.Transparent;
            page.Controls.Add(spacer);

            return page;
        }

        private Panel BuildLogsPage()
        {
            Panel page = new Panel();

            Panel bar = new Panel();
            bar.Bounds = new Rectangle(20, 14, 544, 34);
            bar.BackColor = Color.Transparent;

            _autoScrollToggle = new ModernToggleSwitch();
            _autoScrollToggle.Location = new Point(0, 6);
            _autoScrollToggle.Checked = true;
            bar.Controls.Add(_autoScrollToggle);

            Label lblAuto = new Label();
            lblAuto.Text = "Défilement auto";
            lblAuto.Font = new Font("Segoe UI", 8.8f);
            lblAuto.ForeColor = Theme.TextSecondary;
            lblAuto.AutoSize = true;
            lblAuto.Location = new Point(52, 8);
            bar.Controls.Add(lblAuto);

            FlatPillButton btnCopy = new FlatPillButton("Copier", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextPrimary, 6);
            btnCopy.Bounds = new Rectangle(286, 2, 76, 28);
            btnCopy.Click += (s, e) => { try { if (!string.IsNullOrEmpty(_logBox.Text)) Clipboard.SetText(_logBox.Text); } catch { } };
            bar.Controls.Add(btnCopy);

            FlatPillButton btnClear = new FlatPillButton("Effacer", Theme.BgCard, Theme.BgCardHover, Theme.BorderSubtle, Theme.TextSecondary, 6);
            btnClear.Bounds = new Rectangle(370, 2, 74, 28);
            btnClear.Click += (s, e) => { _logBox.Clear(); };
            bar.Controls.Add(btnClear);

            FlatPillButton btnFile = new FlatPillButton("jarvis.log", Theme.BgCard, Theme.BgCardHover, Theme.Cyan, Theme.CyanLight, 6);
            btnFile.Bounds = new Rectangle(452, 2, 92, 28);
            btnFile.Click += (s, e) => { try { Process.Start("notepad.exe", ConfigStore.LogPath); } catch { } };
            bar.Controls.Add(btnFile);
            page.Controls.Add(bar);

            Panel frame = new Panel();
            frame.Bounds = new Rectangle(20, 56, 544, 378);
            frame.BackColor = Theme.BorderSubtle;
            frame.Padding = new Padding(1);

            _logBox = new RichTextBox();
            _logBox.Dock = DockStyle.Fill;
            _logBox.ReadOnly = true;
            _logBox.BorderStyle = BorderStyle.None;
            _logBox.BackColor = Color.FromArgb(7, 11, 20);
            _logBox.ForeColor = Color.FromArgb(203, 213, 225);
            _logBox.Font = new Font("Consolas", 8.8f);
            _logBox.WordWrap = true;
            frame.Controls.Add(_logBox);
            page.Controls.Add(frame);

            return page;
        }

        private void RefreshLogs(bool force = false)
        {
            if (_logBox == null || IsDisposed) return;
            if (_tray != null)
            {
                long v = _tray.LogVersion;
                if (!force && v == _lastLogVersion) return;
                _lastLogVersion = v;
                _logBox.Text = _tray.GetRecentLogText();
            }
            else if (force || _logBox.TextLength == 0)
            {
                try
                {
                    if (File.Exists(ConfigStore.LogPath))
                    {
                        using (FileStream fs = new FileStream(ConfigStore.LogPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                        using (StreamReader sr = new StreamReader(fs, Encoding.UTF8))
                        {
                            _logBox.Text = sr.ReadToEnd();
                        }
                    }
                }
                catch { }
            }
            if (_autoScrollToggle != null && _autoScrollToggle.Checked && _logBox.TextLength > 0)
            {
                _logBox.SelectionStart = _logBox.TextLength;
                _logBox.ScrollToCaret();
            }
        }

        private void LoadConfigIntoControls()
        {
            _swStartup.Checked = _cfg.StartupEnabled;
            _cbStartupBehavior.SelectedIndex = _cfg.StartupBehavior == "wake_word" ? 1 : (_cfg.StartupBehavior == "always_live" ? 2 : 0);
            _slStartupDelay.Value = _cfg.StartupDelaySeconds;
            _cbDefaultMode.SelectedIndex = _cfg.DefaultMode == "always_live" ? 1 : 0;
            _swConsole.Checked = _cfg.ShowConsole;

            SelectComboItem(_cbWakeWord, _cfg.WakeWord);
            _tbHotkey.Text = _cfg.Hotkey;
            _slWakeThreshold.Value = _cfg.WakeThreshold;
            _slVadThreshold.Value = _cfg.VadThreshold;
            _slPatience.Value = _cfg.WakePatience;
            _slCooldown.Value = _cfg.PostStandbyCooldown;

            SelectComboItem(_cbVoice, _cfg.Voice);
            _tbModel.Text = _cfg.Model;
            _swEchoGate.Checked = _cfg.EnableEchoGate;
            _swChimes.Checked = _cfg.EnableChimes;

            _swPcControl.Checked = _cfg.EnablePcControl;
            _swOverlay.Checked = _cfg.EnableOverlay;
            _swConfirmDestructive.Checked = _cfg.ConfirmDestructive;
            _swScreenVision.Checked = _cfg.EnableScreenVision;
            _cbVisionMode.SelectedIndex = _cfg.VisionMode == "on_demand" ? 1 : (_cfg.VisionMode == "live_eco" ? 2 : 0);
            _cbVisionMode.Enabled = _cfg.EnableScreenVision;
            _slScreenFps.Value = _cfg.ScreenFps;
            _slScreenFps.Enabled = _cfg.EnableScreenVision && _cfg.VisionMode == "live_eco";
            _swHudEnabled.Checked = _cfg.HudEnabled;
            SelectComboItem(_cbHudMonitor, _cfg.HudMonitor);
            SelectComboItem(_cbHudCorner, _cfg.HudCorner);
            _slHudOpacity.Value = _cfg.HudOpacity;
            _slHudCardOpacity.Value = _cfg.HudCardOpacity;
            _slHudFontScale.Value = _cfg.HudFontScale;
            _swHudAcrylic.Checked = _cfg.HudAcrylic;
            _cbHudMonitor.Enabled = _cfg.HudEnabled;
            _cbHudCorner.Enabled = _cfg.HudEnabled;
            _slHudOpacity.Enabled = _cfg.HudEnabled;
            _slHudCardOpacity.Enabled = _cfg.HudEnabled;
            _slHudFontScale.Enabled = _cfg.HudEnabled;
            _swHudAcrylic.Enabled = _cfg.HudEnabled;
            _tbPerplexityKey.Text = _cfg.PerplexityApiKey ?? "";
            _tbFirecrawlKey.Text = _cfg.FirecrawlApiKey ?? "";

            if (_dirtyLabel != null) _dirtyLabel.Visible = false;
        }

        private static void SelectComboItem(ComboBox cb, string val)
        {
            for (int i = 0; i < cb.Items.Count; i++)
            {
                if (string.Equals(cb.Items[i].ToString(), val, StringComparison.OrdinalIgnoreCase))
                {
                    cb.SelectedIndex = i;
                    return;
                }
            }
            if (!string.IsNullOrEmpty(val))
            {
                cb.Items.Add(val);
                cb.SelectedIndex = cb.Items.Count - 1;
            }
        }

        private void SaveFromControls(bool restartIfRunning)
        {
            _cfg.StartupEnabled = _swStartup.Checked;
            _cfg.StartupBehavior = _cbStartupBehavior.SelectedIndex == 1 ? "wake_word" : (_cbStartupBehavior.SelectedIndex == 2 ? "always_live" : "prompt");
            _cfg.StartupDelaySeconds = (int)Math.Round(_slStartupDelay.Value);
            _cfg.DefaultMode = _cbDefaultMode.SelectedIndex == 1 ? "always_live" : "wake_word";
            _cfg.ShowConsole = _swConsole.Checked;

            _cfg.WakeWord = _cbWakeWord.SelectedItem != null ? _cbWakeWord.SelectedItem.ToString() : "hey_jarvis";
            _cfg.Hotkey = _tbHotkey.Text.Trim();
            _cfg.WakeThreshold = Math.Round(_slWakeThreshold.Value, 2);
            _cfg.VadThreshold = Math.Round(_slVadThreshold.Value, 2);
            _cfg.WakePatience = (int)Math.Round(_slPatience.Value);
            _cfg.PostStandbyCooldown = Math.Round(_slCooldown.Value, 1);

            _cfg.Voice = _cbVoice.SelectedItem != null ? _cbVoice.SelectedItem.ToString() : "fr-fr-assistant-2";
            _cfg.Model = _tbModel.Text.Trim();
            _cfg.EnableEchoGate = _swEchoGate.Checked;
            _cfg.EnableChimes = _swChimes.Checked;

            _cfg.EnablePcControl = _swPcControl.Checked;
            _cfg.EnableOverlay = _swOverlay.Checked;
            _cfg.ConfirmDestructive = _swConfirmDestructive.Checked;
            _cfg.EnableScreenVision = _swScreenVision.Checked;
            _cfg.VisionMode = _cbVisionMode.SelectedIndex == 1 ? "on_demand" : (_cbVisionMode.SelectedIndex == 2 ? "live_eco" : "speech_gated");
            _cfg.ScreenFps = Math.Round(_slScreenFps.Value, 1);
            _cfg.HudEnabled = _swHudEnabled.Checked;
            _cfg.HudMonitor = _cbHudMonitor.SelectedItem != null ? _cbHudMonitor.SelectedItem.ToString() : "primary";
            _cfg.HudCorner = _cbHudCorner.SelectedItem != null ? _cbHudCorner.SelectedItem.ToString() : "top_right";
            _cfg.HudOpacity = Math.Round(_slHudOpacity.Value, 2);
            _cfg.HudCardOpacity = Math.Round(_slHudCardOpacity.Value, 2);
            _cfg.HudFontScale = Math.Round(_slHudFontScale.Value, 2);
            _cfg.HudAcrylic = _swHudAcrylic.Checked;
            _cfg.PerplexityApiKey = _tbPerplexityKey.Text.Trim();
            _cfg.FirecrawlApiKey = _tbFirecrawlKey.Text.Trim();

            _cfg.Normalize();
            ConfigStore.Save(_cfg);
            ConfigStore.SyncStartupShortcut(_cfg, _projectDir);

            if (_dirtyLabel != null) _dirtyLabel.Visible = false;

            if (_tray != null)
            {
                _tray.ReloadConfig(_cfg, restartIfRunning);
                UpdateStatusPill();
            }
        }

        private static string ResolveApiKey()
        {
            string k = Environment.GetEnvironmentVariable("GEMINI_API_KEY");
            if (string.IsNullOrEmpty(k)) k = Environment.GetEnvironmentVariable("GEMINI_API_KEY", EnvironmentVariableTarget.User);
            if (string.IsNullOrEmpty(k)) k = Environment.GetEnvironmentVariable("GEMINI_API_KEY", EnvironmentVariableTarget.Machine);
            return k;
        }
    }

    // =========================================================================
    // System Tray Supervisor (Thread-Safe UI Marshaling + Win32 Job Object)
    // =========================================================================

    internal sealed class JarvisTrayContext : ApplicationContext
    {
        private readonly string _projectDir;
        private readonly string _pythonExe;
        private readonly string _scriptPath;
        private readonly List<string> _extraArgs;
        private readonly EventWaitHandle _pingEvent;
        private readonly IntPtr _jobHandle;
        private readonly NotifyIcon _trayIcon;
        private readonly ToolStripMenuItem _statusItem;
        private readonly ToolStripMenuItem _toggleModeItem;
        private readonly Control _uiInvoker;

        private readonly Queue<string> _recentLines = new Queue<string>();
        private readonly object _logLock = new object();
        private long _logVersion;

        private JarvisConfig _config;
        private Process _child;
        private JarvisSettingsForm _settingsForm;
        private bool _alwaysLive;
        private bool _showConsole;
        private bool _stopping;
        private Thread _pingThread;

        public bool IsRunning { get { return _child != null && !_child.HasExited; } }
        public bool IsAlwaysLive { get { return _alwaysLive; } }
        public long LogVersion { get { lock (_logLock) { return _logVersion; } } }

        public JarvisTrayContext(
            string projectDir,
            JarvisConfig config,
            bool alwaysLive,
            bool showConsole,
            List<string> extraArgs,
            EventWaitHandle pingEvent)
        {
            _projectDir = projectDir;
            _config = config.Clone();
            _pythonExe = Path.Combine(projectDir, ".venv", "Scripts", "python.exe");
            _scriptPath = Path.Combine(projectDir, "voice_mode.py");
            _alwaysLive = alwaysLive;
            _showConsole = showConsole;
            _extraArgs = extraArgs;
            _pingEvent = pingEvent;

            // Hidden control guarantees safe Invoke/BeginInvoke back to the STA UI thread
            _uiInvoker = new Control();
            IntPtr h = _uiInvoker.Handle;
            if (h == IntPtr.Zero) { }

            _jobHandle = NativeMethods.CreateKillOnCloseJob();

            _statusItem = new ToolStripMenuItem();
            _statusItem.Enabled = false;
            _statusItem.ForeColor = Theme.CyanLight;

            ToolStripMenuItem settingsItem = new ToolStripMenuItem("⚙  Paramètres & Tableau de bord");
            settingsItem.ForeColor = Theme.TextPrimary;
            settingsItem.Click += (s, e) => { OpenSettings(); };

            _toggleModeItem = new ToolStripMenuItem();
            _toggleModeItem.ForeColor = Theme.TextPrimary;
            _toggleModeItem.Click += (s, e) => { ToggleMode(); };

            ToolStripMenuItem restartItem = new ToolStripMenuItem("↻  Redémarrer Jarvis");
            restartItem.ForeColor = Theme.TextPrimary;
            restartItem.Click += (s, e) => { RestartChild(); };

            ToolStripMenuItem openLogItem = new ToolStripMenuItem("📄  Ouvrir jarvis.log");
            openLogItem.ForeColor = Theme.TextSecondary;
            openLogItem.Click += (s, e) => { try { Process.Start("notepad.exe", ConfigStore.LogPath); } catch { } };

            ToolStripMenuItem quitItem = new ToolStripMenuItem("✕  Quitter Jarvis");
            quitItem.ForeColor = Color.FromArgb(248, 113, 113);
            quitItem.Click += (s, e) => { Shutdown(); };

            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Renderer = new ToolStripProfessionalRenderer(new DarkColorTable());
            menu.BackColor = Theme.BgRail;
            menu.ForeColor = Theme.TextPrimary;
            menu.ShowImageMargin = false;
            menu.Items.Add(_statusItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(settingsItem);
            menu.Items.Add(_toggleModeItem);
            menu.Items.Add(restartItem);
            menu.Items.Add(openLogItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(quitItem);

            _trayIcon = new NotifyIcon();
            try { _trayIcon.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); }
            catch { _trayIcon.Icon = SystemIcons.Application; }
            _trayIcon.ContextMenuStrip = menu;
            _trayIcon.Visible = true;
            // Clicking or double-clicking the Jarvis tray icon opens Settings & Dashboard directly!
            _trayIcon.DoubleClick += (s, e) => { OpenSettings(); };

            StartPingListener();
            StartChild();
        }

        private void RunOnUi(Action action)
        {
            if (_uiInvoker != null && _uiInvoker.IsHandleCreated && !_uiInvoker.IsDisposed)
            {
                try { _uiInvoker.BeginInvoke(action); } catch { }
            }
        }

        public void OpenSettings()
        {
            if (_settingsForm != null && !_settingsForm.IsDisposed)
            {
                _settingsForm.WindowState = FormWindowState.Normal;
                _settingsForm.BringToFront();
                _settingsForm.Activate();
                return;
            }
            _settingsForm = new JarvisSettingsForm(_projectDir, _config, this);
            _settingsForm.FormClosed += (s, e) => { _settingsForm = null; };
            _settingsForm.Show();
            _settingsForm.Activate();
        }

        public void ReloadConfig(JarvisConfig newConfig, bool restartNow)
        {
            _config = newConfig.Clone();
            _showConsole = _config.ShowConsole;
            if (restartNow) RestartChild();
        }

        public void ToggleMode()
        {
            _alwaysLive = !_alwaysLive;
            RestartChild();
        }

        private void UpdateMenuLabels()
        {
            string modeLabel = _alwaysLive ? "Jarvis • Always-Live" : "Jarvis • Veille « Hey Jarvis »";
            _statusItem.Text = modeLabel;
            _toggleModeItem.Text = _alwaysLive
                ? "◎  Passer en veille (« Hey Jarvis »)"
                : "◈  Passer en Mode Always-Live";
            _trayIcon.Text = modeLabel;
        }

        private void ShowBalloon(string title, string text)
        {
            try
            {
                _trayIcon.BalloonTipTitle = title;
                _trayIcon.BalloonTipText = text;
                _trayIcon.BalloonTipIcon = ToolTipIcon.Info;
                _trayIcon.ShowBalloonTip(2800);
            }
            catch { }
        }

        private void StartPingListener()
        {
            _pingThread = new Thread(() =>
            {
                while (!_stopping)
                {
                    if (_pingEvent.WaitOne(400))
                    {
                        if (_stopping) break;
                        RunOnUi(() => { OpenSettings(); });
                    }
                }
            });
            _pingThread.IsBackground = true;
            _pingThread.Start();
        }

        private void AppendLog(string line)
        {
            if (line == null) return;
            lock (_logLock)
            {
                _recentLines.Enqueue(line);
                while (_recentLines.Count > 500) _recentLines.Dequeue();
                _logVersion++;
                try { File.AppendAllText(ConfigStore.LogPath, line + Environment.NewLine, Encoding.UTF8); }
                catch { }
            }
        }

        public string GetRecentLogText()
        {
            lock (_logLock)
            {
                return string.Join(Environment.NewLine, _recentLines.ToArray());
            }
        }

        private void StartChild()
        {
            UpdateMenuLabels();

            if (!File.Exists(_pythonExe) || !File.Exists(_scriptPath))
            {
                MessageBox.Show(
                    string.Format("Impossible de trouver Jarvis dans :\n{0}", _projectDir),
                    "Jarvis — Erreur", MessageBoxButtons.OK, MessageBoxIcon.Error);
                Shutdown();
                return;
            }

            try
            {
                File.WriteAllText(ConfigStore.LogPath,
                    string.Format("=== Jarvis démarré le {0:yyyy-MM-dd HH:mm:ss} (alwaysLive={1}) ==={2}",
                        DateTime.Now, _alwaysLive, Environment.NewLine),
                    Encoding.UTF8);
            }
            catch { }

            List<string> args = new List<string>();
            args.Add("-u");
            args.Add("\"" + _scriptPath + "\"");
            args.Add("--config");
            args.Add("\"" + ConfigStore.ConfigPath + "\"");
            args.Add(_alwaysLive ? "--always-live" : "--wake-mode");
            foreach (string extra in _extraArgs)
            {
                args.Add(extra.Contains(" ") ? "\"" + extra + "\"" : extra);
            }

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = _pythonExe;
            psi.Arguments = string.Join(" ", args.ToArray());
            psi.WorkingDirectory = _projectDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = !_showConsole;
            psi.RedirectStandardOutput = !_showConsole;
            psi.RedirectStandardError = !_showConsole;
            if (!_showConsole)
            {
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;
            }

            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";

            if (string.IsNullOrEmpty(psi.EnvironmentVariables["GEMINI_API_KEY"]))
            {
                string key = Environment.GetEnvironmentVariable("GEMINI_API_KEY", EnvironmentVariableTarget.User);
                if (string.IsNullOrEmpty(key))
                    key = Environment.GetEnvironmentVariable("GEMINI_API_KEY", EnvironmentVariableTarget.Machine);
                if (!string.IsNullOrEmpty(key))
                    psi.EnvironmentVariables["GEMINI_API_KEY"] = key;
            }

            Process proc = new Process();
            proc.StartInfo = psi;
            proc.EnableRaisingEvents = true;
            if (!_showConsole)
            {
                proc.OutputDataReceived += (s, e) => { if (e.Data != null) AppendLog(e.Data); };
                proc.ErrorDataReceived += (s, e) => { if (e.Data != null) AppendLog("[ERR] " + e.Data); };
            }

            proc.Exited += (s, e) =>
            {
                if (_stopping) return;
                int code = -1;
                try { code = proc.ExitCode; } catch { }
                RunOnUi(() =>
                {
                    if (_stopping) return;
                    if (code != 0)
                    {
                        string tail = GetRecentLogText();
                        if (tail.Length > 1200) tail = tail.Substring(tail.Length - 1200);
                        MessageBox.Show(
                            string.Format("Jarvis s'est arrêté (code {0}).\n\nDerniers logs :\n{1}\n\nLog complet : {2}",
                                code, tail, ConfigStore.LogPath),
                            "Jarvis — Arrêt inattendu", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    }
                    Shutdown();
                });
            };

            try
            {
                proc.Start();
                if (_jobHandle != IntPtr.Zero) NativeMethods.AssignProcessToJobObject(_jobHandle, proc.Handle);
                if (!_showConsole)
                {
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();
                }
                _child = proc;

                ShowBalloon("Jarvis activé", _alwaysLive
                    ? "Mode Always-Live — parle directement (double-clic icône = Paramètres)."
                    : string.Format("Dis « {0} » ou {1} (double-clic icône = Paramètres).", _config.WakeWord, _config.Hotkey));
            }
            catch (Exception ex)
            {
                MessageBox.Show("Échec du lancement de Jarvis : " + ex.Message, "Jarvis", MessageBoxButtons.OK, MessageBoxIcon.Error);
                Shutdown();
            }
        }

        private void KillChild()
        {
            Process p = _child;
            _child = null;
            if (p != null)
            {
                try { if (!p.HasExited) p.Kill(); } catch { }
                try { p.Dispose(); } catch { }
            }
        }

        public void RestartChild()
        {
            _stopping = true;
            KillChild();
            _stopping = false;
            StartChild();
        }

        private void Shutdown()
        {
            if (_stopping) return;
            _stopping = true;
            KillChild();
            try
            {
                if (_settingsForm != null && !_settingsForm.IsDisposed) _settingsForm.Close();
            }
            catch { }
            try
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            catch { }
            if (_jobHandle != IntPtr.Zero)
            {
                try { NativeMethods.CloseHandle(_jobHandle); } catch { }
            }
            try { _uiInvoker.Dispose(); } catch { }
            ExitThread();
        }
    }

    // =========================================================================
    // Entry Point
    // =========================================================================

    internal static class Program
    {
        private const string MutexName = @"Local\JarvisVoiceMode_SingleInstance_v1";
        private const string PingEventName = @"Local\JarvisVoiceMode_Ping_v1";
        private const string DefaultProjectDir = @"C:\Users\studi\Desktop\UV\voice-mode";

        private static string ResolveProjectDir()
        {
            string projectDir = Environment.GetEnvironmentVariable("JARVIS_HOME");
            if (!string.IsNullOrEmpty(projectDir) && Directory.Exists(projectDir)) return projectDir;
            string exeDir = Path.GetDirectoryName(Application.ExecutablePath);
            if (!string.IsNullOrEmpty(exeDir) && File.Exists(Path.Combine(exeDir, "voice_mode.py"))) return exeDir;
            return DefaultProjectDir;
        }

        [STAThread]
        private static int Main(string[] args)
        {
            NativeMethods.EnablePerMonitorDpi();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            bool startupPrompt = false;
            bool openSettingsOnly = false;
            bool? forcedAlwaysLive = null;
            bool? forcedConsole = null;
            int delaySeconds = 0;
            List<string> extraArgs = new List<string>();

            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a.Equals("--startup-prompt", StringComparison.OrdinalIgnoreCase)) startupPrompt = true;
                else if (a.Equals("--settings", StringComparison.OrdinalIgnoreCase)) openSettingsOnly = true;
                else if (a.Equals("--always-live", StringComparison.OrdinalIgnoreCase)) forcedAlwaysLive = true;
                else if (a.Equals("--wake-mode", StringComparison.OrdinalIgnoreCase)) forcedAlwaysLive = false;
                else if (a.Equals("--console", StringComparison.OrdinalIgnoreCase)) forcedConsole = true;
                else if (a.Equals("--delay", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    int parsed;
                    if (int.TryParse(args[++i], out parsed) && parsed > 0) delaySeconds = Math.Min(parsed, 30);
                }
                else extraArgs.Add(a);
            }

            string projectDir = ResolveProjectDir();
            JarvisConfig cfg = ConfigStore.Load();

            // Opening settings standalone works even if Jarvis is not running
            if (openSettingsOnly)
            {
                // If Jarvis IS already running, ping it to open its live Settings dashboard!
                bool newCheck;
                using (Mutex check = new Mutex(true, MutexName, out newCheck))
                {
                    if (!newCheck)
                    {
                        try
                        {
                            using (EventWaitHandle existing = EventWaitHandle.OpenExisting(PingEventName))
                                existing.Set();
                        }
                        catch { }
                        return 0;
                    }
                }
                using (JarvisSettingsForm sf = new JarvisSettingsForm(projectDir, cfg, null))
                {
                    sf.ShowDialog();
                }
                return 0;
            }

            bool createdNew;
            using (Mutex mutex = new Mutex(true, MutexName, out createdNew))
            {
                if (!createdNew)
                {
                    // If user double-clicks Jarvis.exe while already running -> open Settings & Dashboard!
                    if (!startupPrompt)
                    {
                        try
                        {
                            using (EventWaitHandle existing = EventWaitHandle.OpenExisting(PingEventName))
                                existing.Set();
                        }
                        catch { }
                    }
                    return 0;
                }

                if (delaySeconds > 0) Thread.Sleep(delaySeconds * 1000);

                bool alwaysLive = forcedAlwaysLive.HasValue
                    ? forcedAlwaysLive.Value
                    : (cfg.DefaultMode == "always_live");

                if (startupPrompt)
                {
                    using (StartupPromptForm prompt = new StartupPromptForm(projectDir, cfg))
                    {
                        prompt.ShowDialog();
                        cfg = prompt.CurrentConfig;
                        if (prompt.Choice == LaunchChoice.Cancel) return 0;
                        alwaysLive = (prompt.Choice == LaunchChoice.AlwaysLive);
                    }
                }

                bool showConsole = forcedConsole.HasValue ? forcedConsole.Value : cfg.ShowConsole;

                using (EventWaitHandle pingEvent = new EventWaitHandle(false, EventResetMode.AutoReset, PingEventName))
                {
                    Application.Run(new JarvisTrayContext(projectDir, cfg, alwaysLive, showConsole, extraArgs, pingEvent));
                }
            }

            return 0;
        }
    }
}

// Jarvis Native Windows Launcher & System Tray Supervisor (C# 5 / .NET Framework 4.x)
// Compiled with: C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe
//
// Modes:
//   Jarvis.exe                        -> Launches Jarvis immediately (Wake-Word mode) + Tray icon
//   Jarvis.exe --startup-prompt       -> Shows sleek dark Windows 11 startup confirmation popup
//   Jarvis.exe --always-live          -> Launches Jarvis directly in Always-Live continuous mode
//   Jarvis.exe --console              -> Launches with visible console window instead of hidden log

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace JarvisLauncher
{
    internal enum LaunchChoice
    {
        Cancel,
        WakeWord,
        AlwaysLive
    }

    internal static class NativeMethods
    {
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_BORDER_COLOR = 34;
        public const int DWMWCP_ROUND = 2;

        public const int JobObjectExtendedLimitInformation = 9;
        public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        public static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll")]
        public static extern bool SetInformationJobObject(
            IntPtr hJob,
            int infoType,
            IntPtr lpJobObjectInfo,
            uint cbJobObjectInfoLength);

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
            try
            {
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                SetProcessDpiAwarenessContext(new IntPtr(-4));
            }
            catch
            {
                try { SetProcessDPIAware(); } catch { }
            }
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
            finally
            {
                Marshal.FreeHGlobal(ptr);
            }
            return job;
        }
    }

    internal sealed class RoundedButton : Button
    {
        private Color _normalBack;
        private Color _hoverBack;
        private Color _borderColor;
        private string _subtitle;
        private bool _hovered;

        public RoundedButton(string title, string subtitle, Color normalBack, Color hoverBack, Color borderColor, Color textColor)
        {
            Text = title;
            _subtitle = subtitle;
            _normalBack = normalBack;
            _hoverBack = hoverBack;
            _borderColor = borderColor;
            ForeColor = textColor;
            FlatStyle = FlatStyle.Flat;
            FlatAppearance.BorderSize = 0;
            Cursor = Cursors.Hand;
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }

        protected override void OnMouseEnter(EventArgs e)
        {
            _hovered = true;
            Invalidate();
            base.OnMouseEnter(e);
        }

        protected override void OnMouseLeave(EventArgs e)
        {
            _hovered = false;
            Invalidate();
            base.OnMouseLeave(e);
        }

        protected override void OnPaint(PaintEventArgs pevent)
        {
            Graphics g = pevent.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;

            Color parentBg = Parent != null ? Parent.BackColor : Color.FromArgb(15, 23, 42);
            using (SolidBrush clearBrush = new SolidBrush(parentBg))
            {
                g.FillRectangle(clearBrush, ClientRectangle);
            }

            Rectangle rect = new Rectangle(1, 1, Width - 3, Height - 3);
            int radius = 10;
            using (GraphicsPath path = CreateRoundedPath(rect, radius))
            using (SolidBrush fill = new SolidBrush(_hovered ? _hoverBack : _normalBack))
            using (Pen border = new Pen(_borderColor, 1.2f))
            {
                g.FillPath(fill, path);
                g.DrawPath(border, path);
            }

            bool hasSub = !string.IsNullOrEmpty(_subtitle);
            using (Font titleFont = new Font("Segoe UI Semibold", 10.5f, FontStyle.Bold))
            using (SolidBrush titleBrush = new SolidBrush(ForeColor))
            {
                if (hasSub)
                {
                    g.DrawString(Text, titleFont, titleBrush, new PointF(16, 8));
                    using (Font subFont = new Font("Segoe UI", 8.5f, FontStyle.Regular))
                    using (SolidBrush subBrush = new SolidBrush(Color.FromArgb(205, ForeColor)))
                    {
                        g.DrawString(_subtitle, subFont, subBrush, new PointF(16, 29));
                    }
                }
                else
                {
                    StringFormat sf = new StringFormat();
                    sf.Alignment = StringAlignment.Center;
                    sf.LineAlignment = StringAlignment.Center;
                    g.DrawString(Text, titleFont, titleBrush, rect, sf);
                }
            }
        }

        private static GraphicsPath CreateRoundedPath(Rectangle bounds, int radius)
        {
            int d = radius * 2;
            GraphicsPath path = new GraphicsPath();
            path.AddArc(bounds.X, bounds.Y, d, d, 180, 90);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270, 90);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0, 90);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    internal sealed class StartupPromptForm : Form
    {
        public LaunchChoice Choice { get; private set; }

        public StartupPromptForm()
        {
            Choice = LaunchChoice.Cancel;
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            TopMost = true;
            ShowInTaskbar = true;
            BackColor = Color.FromArgb(15, 23, 42);
            ForeColor = Color.FromArgb(241, 245, 249);
            ClientSize = new Size(440, 310);
            Text = "Jarvis — Activation au démarrage";
            KeyPreview = true;

            try
            {
                Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            }
            catch { }

            BuildUi();
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            try
            {
                int dark = 1;
                NativeMethods.DwmSetWindowAttribute(Handle, NativeMethods.DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int));
                int round = NativeMethods.DWMWCP_ROUND;
                NativeMethods.DwmSetWindowAttribute(Handle, NativeMethods.DWMWA_WINDOW_CORNER_PREFERENCE, ref round, sizeof(int));
                int border = 0x0048352D; // COLORREF BGR for subtle slate border
                NativeMethods.DwmSetWindowAttribute(Handle, NativeMethods.DWMWA_BORDER_COLOR, ref border, sizeof(int));
            }
            catch { }
        }

        private void BuildUi()
        {
            PictureBox badge = new PictureBox();
            badge.Size = new Size(46, 46);
            badge.Location = new Point(24, 22);
            badge.BackColor = Color.Transparent;
            badge.Paint += (s, e) =>
            {
                Graphics g = e.Graphics;
                g.SmoothingMode = SmoothingMode.AntiAlias;
                using (Pen outer = new Pen(Color.FromArgb(56, 189, 248), 3f))
                {
                    g.DrawArc(outer, 4, 4, 38, 38, 210, 290);
                }
                using (Pen inner = new Pen(Color.FromArgb(125, 211, 252), 2f))
                {
                    g.DrawArc(inner, 11, 11, 24, 24, 30, 280);
                }
                using (SolidBrush core = new SolidBrush(Color.FromArgb(56, 189, 248)))
                {
                    g.FillEllipse(core, 17, 17, 12, 12);
                }
            };
            Controls.Add(badge);

            Label title = new Label();
            title.Text = "Activer Jarvis maintenant ?";
            title.Font = new Font("Segoe UI Semibold", 14.5f, FontStyle.Bold);
            title.ForeColor = Color.FromArgb(248, 250, 252);
            title.AutoSize = true;
            title.Location = new Point(82, 22);
            Controls.Add(title);

            Label subtitle = new Label();
            subtitle.Text = "Assistant vocal mains libres + contrôle PC UpDive";
            subtitle.Font = new Font("Segoe UI", 9.5f, FontStyle.Regular);
            subtitle.ForeColor = Color.FromArgb(148, 163, 184);
            subtitle.AutoSize = true;
            subtitle.Location = new Point(84, 51);
            Controls.Add(subtitle);

            RoundedButton btnWake = new RoundedButton(
                "Activer Jarvis  (« Hey Jarvis »)",
                "Veille locale ultra-légère + raccourci Ctrl+Alt+V",
                Color.FromArgb(14, 165, 233),
                Color.FromArgb(56, 189, 248),
                Color.FromArgb(125, 211, 252),
                Color.White);
            btnWake.Size = new Size(392, 56);
            btnWake.Location = new Point(24, 96);
            btnWake.Click += (s, e) => { Choice = LaunchChoice.WakeWord; DialogResult = DialogResult.OK; Close(); };
            Controls.Add(btnWake);

            RoundedButton btnAlways = new RoundedButton(
                "Mode Always-Live  (Écoute continue)",
                "Micro ouvert en direct sur Gemini 4 Live sans mot-clé",
                Color.FromArgb(30, 41, 59),
                Color.FromArgb(51, 65, 85),
                Color.FromArgb(99, 102, 241),
                Color.FromArgb(241, 245, 249));
            btnAlways.Size = new Size(392, 56);
            btnAlways.Location = new Point(24, 164);
            btnAlways.Click += (s, e) => { Choice = LaunchChoice.AlwaysLive; DialogResult = DialogResult.OK; Close(); };
            Controls.Add(btnAlways);

            RoundedButton btnLater = new RoundedButton(
                "Non, plus tard  (Esc)",
                null,
                Color.FromArgb(22, 30, 46),
                Color.FromArgb(38, 49, 71),
                Color.FromArgb(51, 65, 85),
                Color.FromArgb(148, 163, 184));
            btnLater.Size = new Size(392, 42);
            btnLater.Location = new Point(24, 234);
            btnLater.Click += (s, e) => { Choice = LaunchChoice.Cancel; DialogResult = DialogResult.Cancel; Close(); };
            Controls.Add(btnLater);

            AcceptButton = btnWake;
            CancelButton = btnLater;
        }
    }

    internal sealed class JarvisTrayContext : ApplicationContext
    {
        private readonly string _projectDir;
        private readonly string _pythonExe;
        private readonly string _scriptPath;
        private readonly string _logPath;
        private readonly List<string> _extraArgs;
        private readonly bool _showConsole;
        private readonly EventWaitHandle _pingEvent;
        private readonly IntPtr _jobHandle;
        private readonly NotifyIcon _trayIcon;
        private readonly ToolStripMenuItem _statusItem;
        private readonly ToolStripMenuItem _toggleModeItem;
        private readonly Queue<string> _recentLines = new Queue<string>();
        private readonly object _logLock = new object();

        private Process _child;
        private bool _alwaysLive;
        private bool _stopping;
        private Thread _pingThread;

        public JarvisTrayContext(
            string projectDir,
            bool alwaysLive,
            bool showConsole,
            List<string> extraArgs,
            EventWaitHandle pingEvent)
        {
            _projectDir = projectDir;
            _pythonExe = Path.Combine(projectDir, ".venv", "Scripts", "python.exe");
            _scriptPath = Path.Combine(projectDir, "voice_mode.py");
            _alwaysLive = alwaysLive;
            _showConsole = showConsole;
            _extraArgs = extraArgs;
            _pingEvent = pingEvent;

            string logDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "Jarvis");
            Directory.CreateDirectory(logDir);
            _logPath = Path.Combine(logDir, "jarvis.log");

            _jobHandle = NativeMethods.CreateKillOnCloseJob();

            _statusItem = new ToolStripMenuItem();
            _statusItem.Enabled = false;

            _toggleModeItem = new ToolStripMenuItem();
            _toggleModeItem.Click += (s, e) =>
            {
                _alwaysLive = !_alwaysLive;
                RestartChild();
            };

            ToolStripMenuItem openLogItem = new ToolStripMenuItem("Ouvrir les logs (jarvis.log)");
            openLogItem.Click += (s, e) =>
            {
                try { Process.Start("notepad.exe", _logPath); } catch { }
            };

            ToolStripMenuItem restartItem = new ToolStripMenuItem("Redémarrer Jarvis");
            restartItem.Click += (s, e) => { RestartChild(); };

            ToolStripMenuItem quitItem = new ToolStripMenuItem("Quitter Jarvis");
            quitItem.Click += (s, e) => { Shutdown(); };

            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Items.Add(_statusItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(_toggleModeItem);
            menu.Items.Add(openLogItem);
            menu.Items.Add(restartItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(quitItem);

            _trayIcon = new NotifyIcon();
            try
            {
                _trayIcon.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            }
            catch
            {
                _trayIcon.Icon = SystemIcons.Application;
            }
            _trayIcon.ContextMenuStrip = menu;
            _trayIcon.Visible = true;
            _trayIcon.DoubleClick += (s, e) =>
            {
                ShowBalloon("Jarvis est actif", _alwaysLive
                    ? "Mode Always-Live actif — parle librement (Esc pour stopper)."
                    : "Dis « Hey Jarvis » ou appuie sur Ctrl+Alt+V (Esc pour stopper).");
            };

            StartPingListener();
            StartChild();
        }

        private void UpdateMenuLabels()
        {
            string modeLabel = _alwaysLive ? "Jarvis • Mode Always-Live" : "Jarvis • Veille « Hey Jarvis »";
            _statusItem.Text = modeLabel;
            _toggleModeItem.Text = _alwaysLive
                ? "Passer en veille (« Hey Jarvis »)"
                : "Passer en Mode Always-Live";
            _trayIcon.Text = modeLabel;
        }

        private void ShowBalloon(string title, string text)
        {
            try
            {
                _trayIcon.BalloonTipTitle = title;
                _trayIcon.BalloonTipText = text;
                _trayIcon.BalloonTipIcon = ToolTipIcon.Info;
                _trayIcon.ShowBalloonTip(3000);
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
                        ShowBalloon("Jarvis est déjà actif", _alwaysLive
                            ? "Mode Always-Live en cours — parle directement."
                            : "Dis « Hey Jarvis » ou appuie sur Ctrl+Alt+V.");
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
                while (_recentLines.Count > 25) _recentLines.Dequeue();
                try
                {
                    File.AppendAllText(_logPath, line + Environment.NewLine, Encoding.UTF8);
                }
                catch { }
            }
        }

        private string GetRecentLogText()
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
                    string.Format("Impossible de trouver Jarvis dans :\n{0}\n\nVérifie que .venv et voice_mode.py existent.", _projectDir),
                    "Jarvis — Erreur de lancement",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                Shutdown();
                return;
            }

            try
            {
                File.WriteAllText(_logPath,
                    string.Format("=== Jarvis started at {0:yyyy-MM-dd HH:mm:ss} (alwaysLive={1}) ==={2}",
                        DateTime.Now, _alwaysLive, Environment.NewLine),
                    Encoding.UTF8);
            }
            catch { }

            List<string> args = new List<string>();
            args.Add("-u");
            args.Add("\"" + _scriptPath + "\"");
            if (_alwaysLive) args.Add("--always-live");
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

            // Refresh GEMINI_API_KEY from Windows User/Machine environment if missing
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
                if (code != 0)
                {
                    string tail = GetRecentLogText();
                    MessageBox.Show(
                        string.Format("Jarvis s'est arrêté (code {0}).\n\nDerniers logs :\n{1}\n\nLog complet : {2}",
                            code, tail, _logPath),
                        "Jarvis — Arrêt inattendu",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Warning);
                }
                Shutdown();
            };

            try
            {
                proc.Start();
                if (_jobHandle != IntPtr.Zero)
                {
                    NativeMethods.AssignProcessToJobObject(_jobHandle, proc.Handle);
                }
                if (!_showConsole)
                {
                    proc.BeginOutputReadLine();
                    proc.BeginErrorReadLine();
                }
                _child = proc;

                ShowBalloon("Jarvis activé", _alwaysLive
                    ? "Mode Always-Live démarré — parle directement !"
                    : "Dis « Hey Jarvis » ou appuie sur Ctrl+Alt+V.");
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
                try
                {
                    if (!p.HasExited) p.Kill();
                }
                catch { }
                try { p.Dispose(); } catch { }
            }
        }

        private void RestartChild()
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
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            catch { }
            if (_jobHandle != IntPtr.Zero)
            {
                try { NativeMethods.CloseHandle(_jobHandle); } catch { }
            }
            ExitThread();
        }
    }

    internal static class Program
    {
        private const string MutexName = @"Local\JarvisVoiceMode_SingleInstance_v1";
        private const string PingEventName = @"Local\JarvisVoiceMode_Ping_v1";
        private const string DefaultProjectDir = @"C:\Users\studi\Desktop\UV\voice-mode";

        [STAThread]
        private static int Main(string[] args)
        {
            NativeMethods.EnablePerMonitorDpi();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            bool startupPrompt = false;
            bool alwaysLive = false;
            bool showConsole = false;
            int delaySeconds = 0;
            List<string> extraArgs = new List<string>();

            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a.Equals("--startup-prompt", StringComparison.OrdinalIgnoreCase))
                {
                    startupPrompt = true;
                }
                else if (a.Equals("--always-live", StringComparison.OrdinalIgnoreCase))
                {
                    alwaysLive = true;
                }
                else if (a.Equals("--console", StringComparison.OrdinalIgnoreCase))
                {
                    showConsole = true;
                }
                else if (a.Equals("--delay", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    int parsed;
                    if (int.TryParse(args[++i], out parsed) && parsed > 0)
                        delaySeconds = Math.Min(parsed, 30);
                }
                else
                {
                    extraArgs.Add(a);
                }
            }

            bool createdNew;
            using (Mutex mutex = new Mutex(true, MutexName, out createdNew))
            {
                if (!createdNew)
                {
                    if (!startupPrompt)
                    {
                        try
                        {
                            using (EventWaitHandle existing = EventWaitHandle.OpenExisting(PingEventName))
                            {
                                existing.Set();
                            }
                        }
                        catch { }
                    }
                    return 0;
                }

                if (delaySeconds > 0)
                {
                    Thread.Sleep(delaySeconds * 1000);
                }

                if (startupPrompt)
                {
                    using (StartupPromptForm prompt = new StartupPromptForm())
                    {
                        prompt.ShowDialog();
                        if (prompt.Choice == LaunchChoice.Cancel)
                            return 0;
                        alwaysLive = (prompt.Choice == LaunchChoice.AlwaysLive);
                    }
                }

                string projectDir = Environment.GetEnvironmentVariable("JARVIS_HOME");
                if (string.IsNullOrEmpty(projectDir) || !Directory.Exists(projectDir))
                {
                    string exeDir = Path.GetDirectoryName(Application.ExecutablePath);
                    if (!string.IsNullOrEmpty(exeDir) && File.Exists(Path.Combine(exeDir, "voice_mode.py")))
                        projectDir = exeDir;
                    else
                        projectDir = DefaultProjectDir;
                }

                using (EventWaitHandle pingEvent = new EventWaitHandle(false, EventResetMode.AutoReset, PingEventName))
                {
                    Application.Run(new JarvisTrayContext(projectDir, alwaysLive, showConsole, extraArgs, pingEvent));
                }
            }

            return 0;
        }
    }
}

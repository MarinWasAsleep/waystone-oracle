using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

namespace WaystoneOracleLauncher
{
    static class Program
    {
        [STAThread]
        static void Main(string[] args)
        {
            string appDir = ResolveAppDir();
            if (appDir == null)
            {
                MessageBox.Show(
                    "Dossier WaystoneOracle introuvable.",
                    "WaystoneOracle",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return;
            }

            string pythonExe = ResolvePythonExe();
            string extraArgs = (args != null && args.Length > 0) ? (" " + string.Join(" ", args)) : "";

            ProcessStartInfo psi = new ProcessStartInfo
            {
                FileName = pythonExe,
                Arguments = "-m waystone_oracle.main" + extraArgs,
                WorkingDirectory = appDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            };
            psi.EnvironmentVariables["PYTHONPATH"] = appDir;

            try
            {
                Process.Start(psi);
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "Erreur au lancement de WaystoneOracle :\n\n" + ex.Message,
                    "WaystoneOracle",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
            }
        }

        private static string ResolveAppDir()
        {
            string exeDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
            if (File.Exists(Path.Combine(exeDir, @"waystone_oracle\main.py")))
            {
                return exeDir;
            }
            string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string fallbackDir = Path.Combine(userProfile, "WaystoneOracle");
            if (File.Exists(Path.Combine(fallbackDir, @"waystone_oracle\main.py")))
            {
                return fallbackDir;
            }
            return null;
        }

        private static string ResolvePythonExe()
        {
            string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string[] candidates =
            {
                Path.Combine(userProfile, @".local\bin\pythonw.exe"),
                Path.Combine(userProfile, @".local\bin\python.exe")
            };
            foreach (string c in candidates)
            {
                if (File.Exists(c)) return c;
            }
            return "pythonw.exe";
        }
    }
}

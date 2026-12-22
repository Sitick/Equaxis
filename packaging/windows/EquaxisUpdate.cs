// Short-lived handoff to Inno Setup. Deployment and rollback remain in Setup.
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;

internal static class EquaxisUpdate
{
    private const string Stable = @"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}";

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string name, uint access, uint share,
        IntPtr attributes, uint disposition, uint flags, IntPtr template);

    private static void MarkInternetDownload(string path)
    {
        var streamName = path + ":Zone.Identifier";
        using (var handle = CreateFile(streamName, 0x40000000, 1, IntPtr.Zero, 2, 0x80, IntPtr.Zero))
        {
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            using (var stream = new FileStream(handle, FileAccess.Write))
            {
                var zone = Encoding.ASCII.GetBytes("[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=https://github.com/Sitick/Equaxis/releases\r\n");
                stream.Write(zone, 0, zone.Length);
            }
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length != 9) return 1;
        string work = args[0], setup = args[1], directory = args[2], key = args[3];
        string previous = args[4], target = args[5], gate = args[6];
        string log = Path.Combine(work, "setup.log");
        string ready = Path.Combine(work, "ready"), proceed = Path.Combine(work, "go");
        string cancel = Path.Combine(work, "cancel"), error = Path.Combine(work, "error");
        string launcher = Path.Combine(directory, "Equaxis.exe");
        bool launch = false;
        bool completed = false;
        try
        {
            long size;
            if (!Regex.IsMatch(gate, @"\AGlobal\\Equaxis\.Update\.[0-9a-f]{64}\z")
                || !Regex.IsMatch(key, @"\ASoftware\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\\{[0-9A-Fa-f-]{36}\}_is1\z")
                || !Regex.IsMatch(target, @"\A" + Stable + @"\z")
                || !Regex.IsMatch(previous, @"\A" + Stable + @"(?:a[0-9]+)?\z")
                || !Regex.IsMatch(args[8], @"\A[0-9a-f]{64}\z")
                || !Int64.TryParse(args[7], out size) || size <= 0 || size > 512L * 1024 * 1024
                || Path.GetFileName(setup) != "Equaxis-" + target + "-windows-x64-Setup.exe")
                throw new InvalidOperationException("Некорректные данные обновления.");
            Version before = new Version(previous.Split('a')[0]), after = new Version(target);
            if (after < before || (after == before && !previous.Contains("a")))
                throw new InvalidOperationException("Версия обновления должна быть новее установленной.");

            using (var mutex = new Mutex(false, gate))
            {
                bool acquired;
                try { acquired = mutex.WaitOne(0); }
                catch (AbandonedMutexException) { acquired = true; }
                if (!acquired)
                    throw new InvalidOperationException("Другое обновление Equaxis уже выполняется.");
                try
                {
                    if (MutexExists(gate + ".Setup"))
                        throw new InvalidOperationException("Мастер обновления Equaxis уже запущен.");
                    CheckRegistration(directory, key, previous);

                    // Tag the file as an Internet download so Windows applies its usual policies.
                    MarkInternetDownload(setup);
                    using (var file = new FileStream(setup, FileMode.Open, FileAccess.Read, FileShare.Read))
                    using (var sha = SHA256.Create())
                    {
                        if (file.Length != size ||
                            BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant() != args[8])
                            throw new InvalidOperationException("Размер или SHA-256 установщика изменились. Скачайте его заново.");
                        var productVersion = FileVersionInfo.GetVersionInfo(setup).ProductVersion;
                        if (productVersion == null || productVersion.Trim() != target)
                            throw new InvalidOperationException("Версия в установщике не соответствует выбранному выпуску.");
                        using (File.Create(ready)) { }
                        var watch = Stopwatch.StartNew();
                        while (!File.Exists(proceed))
                        {
                            if (File.Exists(cancel) || watch.Elapsed.TotalSeconds >= 90) return 1;
                            Thread.Sleep(100);
                        }

                        watch.Restart();
                        while (MutexExists(gate + ".Running") || InstallationProcessesRunning(directory))
                        {
                            if (watch.Elapsed.TotalSeconds >= 30)
                                throw new InvalidOperationException("Закройте остальные экземпляры Equaxis из этого каталога и повторите обновление.");
                            Thread.Sleep(100);
                        }
                        CheckRegistration(directory, key, previous);
                        string switches = "/EQXUPDATE /EQXPREVIOUS=" + previous + " /EQXGATE=" + gate
                            + " /DIR=\"" + directory + "\" /LOG=\"" + log + "\" /NORESTART";
                        using (var installer = Open(setup, switches, work))
                        {
                            if (installer == null)
                                throw new InvalidOperationException("Windows не запустила мастер установки.");
                            if (!installer.WaitForExit(3600000))
                                throw new InvalidOperationException("Мастер установки ещё открыт. Дождитесь его завершения.");
                            CheckOutcome(installer.ExitCode, directory, key, previous, target, log);
                        }
                    }
                    launch = true;
                    try { File.Delete(setup); }
                    catch (IOException) { }
                    catch (UnauthorizedAccessException) { }
                }
                finally { mutex.ReleaseMutex(); }
            }
            if (launch)
            {
                using (var restarted = Open(launcher, "", directory))
                {
                    if (restarted == null)
                        throw new InvalidOperationException("Обновление установлено. Откройте Equaxis из меню «Пуск».");
                }
            }
            completed = true;
            return 0;
        }
        catch (Exception problem)
        {
            var shellError = problem as Win32Exception;
            var message = shellError != null && shellError.NativeErrorCode == 1223
                ? "Запуск мастера обновления отменён." : problem.Message;
            if (File.Exists(proceed))
            {
                if (PreviousInstallationIntact(directory, key, previous))
                {
                    message += "\n\nОткройте Equaxis из меню «Пуск».";
                    if (File.Exists(setup))
                        message += " Проверенный установщик сохранён для повторной попытки.";
                }
                if (File.Exists(log)) message += "\n\nЖурнал установки\n" + log;
                MessageBox.Show(message, "Обновление Equaxis", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
            else
            {
                try { File.WriteAllText(error, message, Encoding.UTF8); } catch (IOException) { }
            }
            return 1;
        }
        finally
        {
            foreach (string flag in new[] { ready, proceed, cancel })
            {
                try { File.Delete(flag); } catch (IOException) { } catch (UnauthorizedAccessException) { }
            }
            if (completed)
            {
                try
                {
                    File.Delete(log);
                    Directory.Delete(work);
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
    }

    private static Process Open(string path, string arguments, string directory)
    {
        return Process.Start(new ProcessStartInfo(path, arguments) {
            UseShellExecute = true, Verb = "open", WorkingDirectory = directory, ErrorDialog = true
        });
    }

    private static bool PreviousInstallationIntact(string directory, string key, string version)
    {
        try { CheckRegistration(directory, key, version); }
        catch (InvalidOperationException) { return false; }
        catch (IOException) { return false; }
        catch (UnauthorizedAccessException) { return false; }
        return true;
    }

    private static bool MutexExists(string name)
    {
        Mutex mutex;
        if (!Mutex.TryOpenExisting(name, out mutex)) return false;
        mutex.Dispose();
        return true;
    }

    private static void CheckRegistration(string directory, string key, string version)
    {
        using (var user = RegistryKey.OpenBaseKey(RegistryHive.CurrentUser, RegistryView.Registry64))
        using (var registration = user.OpenSubKey(key))
        {
            var location = registration == null ? null : registration.GetValue("InstallLocation") as string;
            if (String.IsNullOrEmpty(location) ||
                !String.Equals(Path.GetFullPath(location).TrimEnd('\\'), directory.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase) ||
                (registration.GetValue("DisplayVersion") as string) != version ||
                !File.Exists(Path.Combine(directory, "Equaxis.exe")) ||
                !File.Exists(Path.Combine(directory, "installed-files.txt")) ||
                Directory.Exists(Path.Combine(directory, ".equaxis-update")))
                throw new InvalidOperationException("Регистрация Equaxis изменилась или в каталоге есть незавершённое развёртывание.");
        }
    }

    private static bool InstallationProcessesRunning(string directory)
    {
        var root = directory.TrimEnd('\\') + "\\";
        foreach (var name in new[] { "Equaxis", "python", "pythonw" })
        {
            bool found = false;
            foreach (var process in Process.GetProcessesByName(name))
            {
                using (process)
                {
                    try { found |= process.MainModule.FileName.StartsWith(root, StringComparison.OrdinalIgnoreCase); }
                    catch (InvalidOperationException) { }
                    catch (Win32Exception) { }
                }
            }
            if (found) return true;
        }
        return false;
    }

    private static void CheckOutcome(int code, string directory, string key, string previous, string target, string log)
    {
        if (code == 0)
        {
            CheckRegistration(directory, key, target);
            return;
        }
        if (code == 20)
            throw new InvalidOperationException("Мастер не завершил очистку резервных файлов. Сохраните резервные данные и журнал для проверки.");
        if (Directory.Exists(Path.Combine(directory, ".equaxis-update")))
            throw new InvalidOperationException("Развёртывание не завершено. Сохраните резервный каталог .equaxis-update и журнал. До проверки состояния не запускайте повторное обновление.");
        var details = File.Exists(log) ? File.ReadAllText(log) : "";
        if (details.Contains("EQAXIS_UPDATE_ROLLED_BACK"))
        {
            CheckRegistration(directory, key, previous);
            throw new InvalidOperationException("Обновление прервано. Мастер подтвердил откат к предыдущей версии Equaxis.");
        }
        if (details.Contains("EQAXIS_UPDATE_APP_RUNNING"))
            throw new InvalidOperationException("Установка заблокирована работающим экземпляром Equaxis.");
        if (details.Contains("EQAXIS_UPDATE_SPACE"))
            throw new InvalidOperationException("Недостаточно места или не удалось проверить свободное место.");
        if (details.Contains("EQAXIS_UPDATE_UNPACK_FAILED"))
            throw new InvalidOperationException("Мастер не смог распаковать компоненты Equaxis.");
        if (details.Contains("EQAXIS_UPDATE_VERSION_CHANGED"))
            throw new InvalidOperationException("Версия зарегистрированной установки изменилась. Выполните проверку обновлений заново.");
        if (code == 2 || code == 5)
            throw new InvalidOperationException("Установка обновления отменена.");
        throw new InvalidOperationException("Установка обновления завершилась ошибкой. Код " + code + ".");
    }
}

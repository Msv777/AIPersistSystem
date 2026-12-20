using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;

internal static class Launcher
{
    [STAThread]
    private static int Main()
    {
        try
        {
            string link = Path.ChangeExtension(Assembly.GetExecutingAssembly().Location, ".lnk");
            if (!File.Exists(link))
                throw new FileNotFoundException("Cannot find the shortcut next to the launcher: " + link, link);
            dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
            dynamic shortcut = shell.CreateShortcut(link);
            string target = shortcut.TargetPath;
            string directory = shortcut.WorkingDirectory;
            string arguments = shortcut.Arguments;
            if (!File.Exists(target))
                throw new FileNotFoundException("Cannot find AIRecall. Update the target of " + Path.GetFileName(link), target);
            using (Process.Start(new ProcessStartInfo(target, arguments)
            {
                WorkingDirectory = string.IsNullOrEmpty(directory) ? Path.GetDirectoryName(target) : directory,
                UseShellExecute = false
            }))
            {
                return 0;
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "AIRecall", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}

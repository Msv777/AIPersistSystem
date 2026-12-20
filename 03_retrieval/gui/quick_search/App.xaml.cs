using System.IO;
using System.Runtime;
using System.Windows;

namespace QuickSearch;

public partial class App : Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        var launchMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        base.OnStartup(e);
        try
        {
            string? backend = null;
            for (var directory = new DirectoryInfo(AppContext.BaseDirectory);
                 directory is not null; directory = directory.Parent)
            {
                var candidate = Path.Combine(directory.FullName, "03_retrieval", "AIrecall", "quick_search.py");
                if (File.Exists(candidate))
                {
                    backend = candidate;
                    break;
                }
            }
            if (backend is null)
                throw new FileNotFoundException("请从 AIRecall 仓库中启动搜索窗。");
            var backendTask = Task.Run(() => new SearchBackend(backend, e.Args, launchMs));
            try
            {
                var profileDir = Path.Combine(Path.GetDirectoryName(backend)!, "data");
                Directory.CreateDirectory(profileDir);
                ProfileOptimization.SetProfileRoot(profileDir);
                ProfileOptimization.StartProfile("adias-jit.profile");
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            MainWindow = new SearchWindow(backend, e.Args, launchMs, backendTask);
            MainWindow.Show();
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "AIRecall", MessageBoxButton.OK, MessageBoxImage.Error);
            Shutdown(1);
        }
    }
}

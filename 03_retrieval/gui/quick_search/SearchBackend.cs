using System.Collections.Concurrent;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;

namespace QuickSearch;

internal sealed class SearchBackend : IDisposable
{
    private readonly Process process;
    private readonly ConcurrentDictionary<int, TaskCompletionSource<JsonElement>> pending = new();
    private int nextId;
    internal event Action<JsonElement>? Status;
    internal event Action? Disconnected;

    internal SearchBackend(string script, string[] args, long? launchMs = null)
    {
        var utf8 = new UTF8Encoding(false);
        var start = new ProcessStartInfo("python.exe")
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            StandardInputEncoding = utf8,
            StandardOutputEncoding = utf8,
        };
        foreach (var arg in new[] { "-B", "-u", script }.Concat(args))
            start.ArgumentList.Add(arg);
        if (launchMs is { } ts && !args.Contains("--launch-ms", StringComparer.Ordinal))
        {
            start.ArgumentList.Add("--launch-ms");
            start.ArgumentList.Add(ts.ToString(CultureInfo.InvariantCulture));
        }
        process = Process.Start(start) ?? throw new InvalidOperationException("Python 未能启动。");
        process.StandardInput.AutoFlush = true;
    }

    internal async Task ReadAsync()
    {
        try
        {
            while (await process.StandardOutput.ReadLineAsync().ConfigureAwait(false) is { } line)
            {
                using var document = JsonDocument.Parse(line);
                var message = document.RootElement;
                if (message.TryGetProperty("id", out var id))
                {
                    if (pending.TryRemove(id.GetInt32(), out var completion))
                        completion.TrySetResult(message.Clone());
                }
                else
                {
                    Status?.Invoke(message.Clone());
                }
            }
        }
        catch (Exception error) when (error is ObjectDisposedException or System.IO.IOException or JsonException)
        {
        }
        finally
        {
            foreach (var request in pending.Values)
                request.TrySetException(new InvalidOperationException("搜索进程已退出。"));
            Disconnected?.Invoke();
        }
    }

    internal async Task<JsonElement> RequestAsync(Dictionary<string, object> request, CancellationToken token = default)
    {
        token.ThrowIfCancellationRequested();
        var completion = new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
        var id = Interlocked.Increment(ref nextId);
        request["id"] = id;
        pending[id] = completion;
        try
        {
            // Requests originate on the WPF dispatcher, keeping writes in order.
            process.StandardInput.WriteLine(JsonSerializer.Serialize(request));
            var timeout = request.ContainsKey("archive_page") ? TimeSpan.FromSeconds(25)
                : request.ContainsKey("conversation") ? TimeSpan.FromSeconds(15)
                : TimeSpan.FromSeconds(10);
            var response = await completion.Task.WaitAsync(timeout, token);
            if (response.TryGetProperty("error", out var error))
                throw new InvalidOperationException(error.GetString());
            return response;
        }
        finally
        {
            pending.TryRemove(id, out _);
        }
    }

    internal void CancelArchive()
    {
        try { process.StandardInput.WriteLine("""{"cancel_archive":true}"""); }
        catch (Exception error) when (error is System.IO.IOException or InvalidOperationException) { }
    }

    public void Dispose()
    {
        try { process.StandardInput.Close(); }
        catch (System.IO.IOException) { }
        process.Dispose();
    }
}

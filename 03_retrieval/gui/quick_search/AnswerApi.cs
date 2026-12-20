using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Windows.Input;

namespace QuickSearch;

internal sealed record AnswerSettings(string Format, string KeyVariable, string Model, string Endpoint, string Shortcut, int SearchDays = 30)
{
    internal static AnswerSettings Default(string format = "Gemini") => format switch
    {
        "OpenAI" => new(format, "OPENAI_API_KEY", "gpt-4.1-mini", "https://api.openai.com/v1/chat/completions", "Ctrl+Enter"),
        "Claude" => new(format, "ANTHROPIC_API_KEY", "claude-haiku-4-5", "https://api.anthropic.com/v1/messages", "Ctrl+Enter"),
        _ => new("Gemini", "GEMINI_API_KEY", "gemini-3.8-flash", "https://generativelanguage.googleapis.com/v1beta/interactions", "Ctrl+Enter"),
    };

    internal KeyGesture Gesture()
    {
        if (!string.IsNullOrWhiteSpace(Shortcut) &&
            new KeyGestureConverter().ConvertFromInvariantString(Shortcut) is KeyGesture gesture &&
            (gesture.Modifiers & (ModifierKeys.Control | ModifierKeys.Alt | ModifierKeys.Windows)) != 0 &&
            gesture.Key is not (Key.Tab or Key.Escape))
            return gesture;
        throw new InvalidOperationException("请输入组合快捷键，例如 Ctrl+Enter。");
    }

    internal Uri GetEndpoint()
    {
        if (!Uri.TryCreate(Endpoint, UriKind.Absolute, out var uri) || uri.UserInfo.Length != 0 ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0 ||
            (uri.Scheme != Uri.UriSchemeHttps && !(uri.IsLoopback && uri.Scheme == Uri.UriSchemeHttp)))
            throw new InvalidOperationException("请输入 HTTPS API 地址，本机网关可使用 HTTP。");
        return uri;
    }

    internal void Validate()
    {
        if (SearchDays < 0)
            throw new InvalidOperationException("查询天数必须是非负整数。");
        if (Format is not ("Gemini" or "OpenAI" or "Claude") || string.IsNullOrWhiteSpace(Model) ||
            string.IsNullOrEmpty(KeyVariable) ||
            !Regex.IsMatch(KeyVariable, @"\A[A-Za-z_][A-Za-z0-9_]{0,127}\z"))
            throw new InvalidOperationException("请填写模型和有效的 API Key 环境变量名。");
        _ = GetEndpoint();
        _ = Gesture();
    }
}

internal sealed class AnswerApi
{
    private static readonly HttpClient Http = new(new HttpClientHandler { AllowAutoRedirect = false });
    private readonly AnswerSettings settings;
    private readonly string key;

    internal AnswerApi(AnswerSettings settings)
    {
        settings.Validate();
        this.settings = settings;
        key = ReadKey(settings.KeyVariable) ??
              (settings.Format == "Gemini" && settings.KeyVariable == "GEMINI_API_KEY" &&
               settings.GetEndpoint().Host == "generativelanguage.googleapis.com" ? ReadKey("GOOGLE_API_KEY") : null)
              ?? throw new InvalidOperationException($"尚未设置环境变量 {settings.KeyVariable}。");
    }

    private static string? ReadKey(string name)
    {
        foreach (var target in new[] { EnvironmentVariableTarget.Process, EnvironmentVariableTarget.User,
                     EnvironmentVariableTarget.Machine })
            if (Environment.GetEnvironmentVariable(name, target)?.Trim() is { Length: > 0 } value)
                return value;
        return null;
    }

    private static readonly object PlanSchema = JsonDocument.Parse("""
        {"type":"object","properties":{"queries":{"type":"array","items":{"type":"string"},"maxItems":3},
        "context":{"type":"array","items":{"type":"integer"},"maxItems":2},"ready":{"type":"boolean"},
        "since":{"type":["string","null"]},"until":{"type":["string","null"]}},
        "required":["queries","context","ready","since","until"],"additionalProperties":false}
        """).RootElement.Clone();

    internal async Task<string> CompleteAsync(string instruction, string input, CancellationToken token,
        Action<string>? onText = null, int maxTokens = 700)
    {
        var stream = onText is not null;
        using var request = new HttpRequestMessage(HttpMethod.Post, settings.GetEndpoint());
        object body;
        if (settings.Format == "Gemini")
        {
            request.Headers.Add("x-goog-api-key", key);
            var generation = new Dictionary<string, object> { ["max_output_tokens"] = maxTokens };
            if (settings.Model == "gemini-3.8-flash")
                generation["thinking_level"] = "low";
            var options = new Dictionary<string, object>
            {
                ["model"] = settings.Model, ["input"] = input, ["system_instruction"] = instruction,
                ["store"] = false, ["stream"] = stream, ["generation_config"] = generation,
            };
            if (!stream)
                options["response_format"] = new { type = "text", mime_type = "application/json", schema = PlanSchema };
            body = options;
        }
        else if (settings.Format == "Claude")
        {
            request.Headers.Add("x-api-key", key);
            request.Headers.Add("anthropic-version", "2023-06-01");
            body = new { model = settings.Model, system = instruction,
                messages = new[] { new { role = "user", content = input } }, max_tokens = maxTokens, stream };
        }
        else
        {
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
            body = new { model = settings.Model, store = false, stream, max_completion_tokens = maxTokens,
                messages = new[] { new { role = "system", content = instruction }, new { role = "user", content = input } } };
        }
        request.Content = new StringContent(JsonSerializer.Serialize(body), Encoding.UTF8, "application/json");
        using var response = await Http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token);
        if (!response.IsSuccessStatusCode)
        {
            var detail = response.StatusCode switch
            {
                HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden => "请检查密钥和模型权限。",
                HttpStatusCode.TooManyRequests => "请求频率或项目额度已达上限。",
                HttpStatusCode.NotFound => "请检查 API 地址和模型名称。",
                _ => "请检查 API 格式、模型和服务状态。",
            };
            throw new InvalidOperationException($"API 返回 {(int)response.StatusCode}。{detail}");
        }
        await using var content = await response.Content.ReadAsStreamAsync(token);
        if (onText is null)
        {
            using var document = await JsonDocument.ParseAsync(content, cancellationToken: token);
            return ReadReply(document.RootElement);
        }

        using var reader = new StreamReader(content);
        var answer = new StringBuilder();
        var data = new StringBuilder();
        var completed = false;
        while (await reader.ReadLineAsync(token) is { } line)
        {
            if (line.StartsWith("data:", StringComparison.Ordinal))
                data.AppendLine(line.AsSpan(5).TrimStart().ToString());
            else if (line.Length == 0 && data.Length > 0)
            {
                if (data.ToString().Trim() == "[DONE]")
                {
                    completed = true;
                    break;
                }
                using var document = JsonDocument.Parse(data.ToString());
                data.Clear();
                var root = document.RootElement;
                var kind = String(root, "event_type") ?? String(root, "type");
                if (kind is "error" or "interaction.failed" || root.TryGetProperty("error", out _))
                    throw new InvalidOperationException("模型生成中断，请重试。");
                if (kind is "interaction.completed" or "message_stop")
                {
                    completed = true;
                    break;
                }
                var chunk = ReadDelta(root, kind);
                if (string.IsNullOrEmpty(chunk))
                    continue;
                answer.Append(chunk);
                onText(chunk);
            }
        }
        token.ThrowIfCancellationRequested();
        if (!completed)
            throw new InvalidOperationException("流式响应提前断开。");
        if (answer.Length == 0)
            throw new InvalidOperationException("API 未返回可显示的文字。");
        return answer.ToString();
    }

    private string ReadReply(JsonElement root)
    {
        if (settings.Format == "OpenAI")
            return String(Field(First(root, "choices"), "message"), "content") ?? "";
        if (settings.Format == "Claude")
            return ReadTextBlocks(root);
        var steps = Field(root, "steps");
        return steps.ValueKind == JsonValueKind.Array
            ? string.Concat(steps.EnumerateArray().Where(step => String(step, "type") == "model_output").Select(ReadTextBlocks))
            : String(root, "output_text") ?? "";
    }

    private string? ReadDelta(JsonElement value, string? kind)
    {
        var delta = Field(value, "delta");
        return settings.Format switch
        {
            "Gemini" when kind == "step.delta" && String(delta, "type") == "text" => String(delta, "text"),
            "Claude" when kind == "content_block_delta" && String(delta, "type") == "text_delta" => String(delta, "text"),
            "OpenAI" => String(Field(First(value, "choices"), "delta"), "content"),
            _ => null,
        };
    }

    private static string ReadTextBlocks(JsonElement node)
    {
        var content = Field(node, "content");
        return content.ValueKind == JsonValueKind.Array
            ? string.Concat(content.EnumerateArray().Where(item => String(item, "type") == "text").Select(item => String(item, "text")))
            : "";
    }

    private static JsonElement First(JsonElement node, string name) =>
        Field(node, name) is { ValueKind: JsonValueKind.Array } array && array.GetArrayLength() > 0 ? array[0] : default;

    private static JsonElement Field(JsonElement node, string name) =>
        node.ValueKind == JsonValueKind.Object && node.TryGetProperty(name, out var value) ? value : default;

    private static string? String(JsonElement node, string name) =>
        Field(node, name) is { ValueKind: JsonValueKind.String } value ? value.GetString() : null;
}

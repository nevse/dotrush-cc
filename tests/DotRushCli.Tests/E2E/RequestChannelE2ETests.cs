using System.Runtime.Versioning;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace DotRushCli.Tests.E2E;

// The request channel against the real DotRush server behind the checkout's proxy.
[Trait("Category", "E2E")]
[UnsupportedOSPlatform("windows")]
public sealed partial class RequestChannelE2ETests(DotRushServerFixture server) : IClassFixture<DotRushServerFixture>
{
    [Fact]
    public async Task Request_hover_returns_the_servers_result_and_the_client_never_sees_the_response()
    {
        Assert.SkipUnless(DotRushServerFixture.Enabled, DotRushServerFixture.SkipReason);
        // On the Greeter class name in Greeter.cs. load-completed can come a moment before the semantic model
        // answers, so the fixture gives hover a few tries.
        var (line, character) =
            DotRushServerFixture.PositionOf(File.ReadAllText(server.GreeterPath), "class Greeter", "class ".Length);
        var result = await server.HoverAsync(server.GreeterPath, line, character, stdout => stdout.Contains("Greeter"));

        Assert.True(result.Exit == 0 && result.Stdout.Contains("Greeter"),
            $"exit {result.Exit}\nstdout: {result.Stdout}\nstderr: {result.Stderr}{server.Diagnostics()}");
        Assert.Equal("", result.Stderr);
        Assert.IsType<JsonObject>(JsonNode.Parse(result.Stdout));
        Assert.Empty(Directory.GetFileSystemEntries(Path.Combine(server.SessionDir, "responses")));
        Assert.DoesNotContain(server.Frames, frame =>
            frame["id"] is JsonValue id && id.TryGetValue<string>(out var text)
            && text.StartsWith(LspChannel.IdPrefix, StringComparison.Ordinal));
    }

    // DotRush#231: findReferences shows where the symbol is declared only when the server honours includeDeclaration.
    [Fact]
    public async Task References_include_the_declaration_when_asked()
    {
        Assert.SkipUnless(DotRushServerFixture.Enabled, DotRushServerFixture.SkipReason);
        var (line, character) =
            DotRushServerFixture.PositionOf(File.ReadAllText(server.GreeterPath), "class Greeter", "class ".Length);
        foreach (var include in new[] { false, true })
        {
            var parameters = new JsonObject
            {
                ["textDocument"] = new JsonObject { ["uri"] = DotRushServerFixture.Uri(server.GreeterPath) },
                ["position"] = new JsonObject { ["line"] = line, ["character"] = character },
                ["context"] = new JsonObject { ["includeDeclaration"] = include },
            };
            var result = await server.RunCliUntilAsync(r => r.Stdout.Contains("App.cs"), TimeSpan.FromSeconds(60),
                "request", "textDocument/references", parameters.ToJsonString());

            Assert.Contains("App.cs", result.Stdout);
            Assert.Equal(include, result.Stdout.Contains("Greeter.cs"));
        }
    }

    [Fact]
    public void Session_through_the_real_wrapper_reports_a_running_loaded_proxy_with_the_channel()
    {
        Assert.SkipUnless(DotRushServerFixture.Enabled, DotRushServerFixture.SkipReason);
        // The wrapper always exports DOTRUSH_DATA_DIR from dotrush_data_dir, which honours CLAUDE_PLUGIN_DATA, so
        // this builds the CLI for real into the proxy's temp data dir and looks the session up there.
        var env = TestProcesses.BaseEnvironment();
        env["CLAUDE_PLUGIN_DATA"] = server.DataDir;
        env["DOTRUSH_SESSION_ID"] = server.SessionId;

        var result = TestProcesses.RunScript(
            Path.Combine(TestProcesses.Checkout, "plugins/dotrush/scripts/dotrush-cli.sh"), ["session"], env,
            server.Workspace, TimeSpan.FromMinutes(5));

        Assert.True(result.Exit == 0, $"exit {result.Exit}\nstdout: {result.Stdout}\nstderr: {result.Stderr}");
        var lines = result.Stdout.Split('\n', StringSplitOptions.RemoveEmptyEntries);
        Assert.Contains($"dir: {server.SessionDir}", lines);
        Assert.Contains(lines, line => RunningProxy().IsMatch(line));
        Assert.Contains("load: completed (1 project)", lines);
        Assert.Contains("channel: available", lines);
        var built = Directory.GetDirectories(Path.Combine(server.DataDir, "cli"));
        Assert.Contains(built, dir => File.Exists(Path.Combine(dir, "DotRushCli.dll")));
    }

    [GeneratedRegex(@"^proxy: running \(pid \d+\)$")]
    private static partial Regex RunningProxy();
}

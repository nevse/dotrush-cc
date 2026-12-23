using System.Runtime.Versioning;
using System.Text.Json.Nodes;

namespace DotRushCli.Tests;

// What `rename preview` says about projects DotRush did not load, for a public property L.Lib.Total used by A.
[UnsupportedOSPlatform("windows")]
public sealed class UnloadedProjectsTests : IDisposable
{
    const string Use = "class Use { int x = new Lib().Total; } // Total, not Totals\n";

    readonly FakeProxy proxy = new();

    public UnloadedProjectsTests()
    {
        Directory.CreateDirectory(Path.Combine(proxy.Workspace, ".git"));
        Write("L/L.csproj", "<Project><PropertyGroup><AssemblyName>Acme.L</AssemblyName></PropertyGroup></Project>");
        Write("A/A.csproj", """<Project><ItemGroup><ProjectReference Include="..\L\L.csproj" /></ItemGroup></Project>""");
        Write("A/Use.cs", Use);
        Loaded("A/A.csproj");  // L is loaded through A, and DotRush does not name it
    }

    public void Dispose() => proxy.Dispose();

    string Write(string relative, string text)
    {
        var path = Path.Combine(proxy.Workspace, relative);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, text);
        return path;
    }

    void Loaded(params string[] projects) => File.WriteAllLines(
        Path.Combine(proxy.Dir, "loaded-projects"), projects.Select(project => Path.Combine(proxy.Workspace, project)));

    static string Position(int line, int character) => $$"""{"line":{{line}},"character":{{character}}}""";

    // Previews Total -> Sum at the declaration, on line 2 of L/Lib.cs, and returns the lines about other projects.
    string[] Preview(string declaration = "    public int Total { get; set; }", string hover = "int Lib.Total { get; set; }")
    {
        var file = Write("L/Lib.cs", $"public class Lib {{\n{declaration}\n}}\n");
        var at = declaration.IndexOf("Total", StringComparison.Ordinal);
        var range = $$$"""{"start":{{{Position(1, at)}}},"end":{{{Position(1, at + 5)}}}}""";
        var uri = new Uri(file).AbsoluteUri;
        proxy.OnMessage = (fake, message) =>
        {
            if (message["id"] is { } id)
            {
                fake.Respond(id.GetValue<string>(), "\"result\":" + message["method"]!.GetValue<string>() switch
                {
                    "textDocument/rename" => $$$"""{"changes":{"{{{uri}}}":[{"range":{{{range}}},"newText":"Sum"}]}}""",
                    "textDocument/definition" => $$"""[{"uri":"{{uri}}","range":{{range}}}]""",
                    _ => new JsonObject { ["contents"] = new JsonObject { ["value"] = hover } }.ToJsonString(),
                });
            }
        };
        var result = proxy.Run("rename", "preview", file, "2", (at + 1).ToString(), "Sum");
        Assert.True(result.Exit == 0, result.Stderr);
        return [.. result.Stdout.Split('\n').Where(line => line.StartsWith("not loaded") || line.StartsWith("projects outside"))];
    }

    [Theory]
    [InlineData("""<ProjectReference Include="$(Root)\L\L.csproj" />""")]
    [InlineData("""<Reference Include="Acme.L, Version=1.0.0.0" />""")]
    [InlineData("""<Reference Include="Other"><HintPath>..\bin\Acme.L.dll</HintPath></Reference>""")]
    [InlineData("""<ProjectReference Include="..\A\A.csproj" />""")]  // through A
    public void An_unloaded_project_that_uses_the_assembly_is_named(string reference)
    {
        Write("B/B.csproj", $"""<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003"><ItemGroup>{reference}</ItemGroup></Project>""");
        Write("B/sub/Use.cs", Use);
        Write("B/obj/Generated.cs", Use);

        Assert.Equal(["not loaded, not renamed: B/B.csproj (2 mentions of Total in 1 file)"], Preview());
    }

    [Fact]
    public void Projects_the_rename_cannot_break_are_not_named()
    {
        const string reference = """<Project><ItemGroup><ProjectReference Include="..\L\L.csproj" /></ItemGroup></Project>""";
        Write("NoReference/N.csproj", "<Project />");
        Write("NoReference/Use.cs", Use);
        Write("NoMention/M.csproj", reference);
        Write("NoMention/M.cs", "class Totals { }\n");
        Write("Broken/X.csproj", "<Project>");
        Write("worktree/.git", "gitdir: /r/.git/worktrees/w\n");
        Write("worktree/B/B.csproj", reference);
        Write("worktree/B/Use.cs", Use);

        Assert.Empty(Preview());
    }

    [Theory]
    [InlineData("    private int Total;", "(field) int Lib.Total", false)]
    [InlineData("    internal int Total;", "(field) int Lib.Total", false)]
    [InlineData("    private protected int Total;", "(field) int Lib.Total", false)]
    [InlineData("    public int F(int Total) => 1;", "(parameter) int Total", false)]
    [InlineData("    int Total = 1;", "(local variable) int Total", false)]
    [InlineData("    protected internal int Total;", "(field) int Lib.Total", true)]
    [InlineData("    public record R(int Total);", "(parameter) int Total", true)]
    [InlineData("    int Total { get; }", "int ILib.Total { get; }", true)]
    public void Only_a_symbol_other_projects_can_see_is_checked(string declaration, string hover, bool named)
    {
        Write("B/B.csproj", """<Project><ItemGroup><ProjectReference Include="..\L\L.csproj" /></ItemGroup></Project>""");
        Write("B/Use.cs", Use);

        Assert.Equal(named ? 1 : 0, Preview(declaration, hover).Length);
    }

    [Fact]
    public void An_older_proxy_that_records_no_projects_is_said_to_be_the_reason()
    {
        File.Delete(Path.Combine(proxy.Dir, "loaded-projects"));

        Assert.Equal(["projects outside the loaded solution: not checked (older proxy; restart Claude Code)"], Preview());
    }

    [Fact]
    public void A_submodule_is_checked_against_the_repository_around_it()
    {
        Write("L/.git", "gitdir: ../.git/modules/L\n");
        Write("B/B.csproj", """<Project><ItemGroup><ProjectReference Include="..\L\L.csproj" /></ItemGroup></Project>""");
        Write("B/Use.cs", Use);

        Assert.Single(Preview());
    }
}

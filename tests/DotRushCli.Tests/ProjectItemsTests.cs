using System.Runtime.Versioning;

namespace DotRushCli.Tests;

[UnsupportedOSPlatform("windows")]
public sealed class ProjectItemsTests : IDisposable
{
    readonly string root = Posix.RealPath(Directory.CreateTempSubdirectory("dotrush-items-").FullName)!;

    public void Dispose() => Directory.Delete(root, recursive: true);

    string Write(string relative, string text)
    {
        var path = Path.Combine(root, relative);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, text);
        return path;
    }

    [Fact]
    public void Only_the_lines_that_name_the_file_itself_are_listed()
    {
        var file = Path.Combine(root, "L", "Greeter.cs");
        var project = Write("B/B.csproj", """
            <Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003"><ItemGroup>
              <Compile Include="Greeter.cs" />
              <Compile Include="..\L\Greeter.cs">
                <Link>Greeter.cs</Link>
              </Compile>
              <Compile Include="..\L\MyGreeter.cs;..\L\Greeter.cs" />
              <Compile Include="..\L\Greeter.Designer.cs">
                <DependentUpon>Greeter.cs</DependentUpon>
              </Compile>
              <Compile Remove="$(Lib)\Greeter.cs" />
              <Compile Include="..\L\*.cs" />
            </ItemGroup></Project>
            """);
        var broken = Write("X/X.csproj", "<Project>");

        Assert.Equal(
            [
                $"{project}:3: <Compile Include=\"..\\L\\Greeter.cs\">",
                $"{project}:6: <Compile Include=\"..\\L\\MyGreeter.cs;..\\L\\Greeter.cs\" />",
                $"{project}:8: <DependentUpon>Greeter.cs</DependentUpon>",
                $"{project}:10: <Compile Remove=\"$(Lib)\\Greeter.cs\" />",
            ],
            ProjectItems.Naming([project, broken], file));
    }

    [Theory]
    [InlineData("public sealed class Welcomer : Base { }", true)]
    [InlineData("record struct Welcomer(int A);", true)]
    [InlineData("interface Welcomer<T> { }", true)]
    [InlineData("public delegate List<int> Welcomer(int a);", true)]
    [InlineData("class Welcomers { }", false)]
    [InlineData("class Other { int Welcomer; }", false)]
    public void Declares_sees_type_declarations_only(string text, bool declares) =>
        Assert.Equal(declares, ProjectItems.Declares(text, "Welcomer"));
}

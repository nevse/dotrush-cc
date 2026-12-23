using System.Runtime.Versioning;
using System.Xml;
using System.Xml.Linq;

namespace DotRushCli;

// A project the rename does not reach: it uses the declaring assembly, is not loaded, and has the old name in its code.
public sealed record UnloadedUse(string Project, int Mentions, int Files);

// Finds the projects a rename leaves behind. DotRush edits only what it loaded, so another product that references the
// same library keeps the old name and stops compiling (issue #31).
// shortcut: reads csproj files as XML without MSBuild, so a reference that comes from an imported .props file is
// missed, and the uses are text matches, comments included; evaluate with MSBuild if that proves too coarse.
[UnsupportedOSPlatform("windows")]
public static class UnloadedProjects
{
    static readonly HashSet<string> SkippedDirectories =
        new(["bin", "obj", "node_modules"], StringComparer.OrdinalIgnoreCase);

    // What a project is called and what it references, each as a csproj file name ("L.csproj") or assembly file ("L.dll").
    sealed record Project(string Path, string Assembly, HashSet<string> References)
    {
        public string File => System.IO.Path.GetFileName(Path);
        public string Directory => System.IO.Path.GetDirectoryName(Path)!;
        public bool Uses(Project other) => References.Contains(other.File) || References.Contains(other.Assembly);
    }

    // The csproj files of the repository that holds file, or of the workspace when it is in none. Other checkouts of
    // the same repository (worktrees) inside it are left out: they have a library of their own.
    public static IReadOnlyList<string> InRepository(string file, string workspace)
    {
        var root = Path.GetDirectoryName(file);
        while (root is not null && !IsCheckout(root))
        {
            root = Path.GetDirectoryName(root);
        }
        return [.. Files(root ?? workspace, ".csproj", dir => !IsCheckout(dir)).Order(StringComparer.Ordinal)];
    }

    // The uses of name in the projects that reference the one declaring it, directly or through others, and that are
    // neither in loaded nor referenced from there: DotRush loads those too, without naming them. Every path is real.
    public static IReadOnlyList<UnloadedUse> Find(
        IReadOnlyList<string> projectFiles, IReadOnlySet<string> loaded, string declaration, string name)
    {
        var projects = projectFiles.Select(Read).OfType<Project>().ToList();
        var declaring = projects.Where(project => IsUnder(declaration, project.Directory))
            .OrderByDescending(project => project.Directory.Length)
            .ThenByDescending(project => loaded.Contains(project.Path)).FirstOrDefault();
        if (declaring is null)
        {
            return [];
        }
        var reached = Closure(projects.Where(project => loaded.Contains(project.Path)).Append(declaring),
            project => projects.Where(other => project.References.Contains(other.File)));
        var dependents = Closure([declaring], project => projects.Where(other => other.Uses(project)));
        var directories = projects.Select(project => project.Directory).ToHashSet(StringComparer.Ordinal);

        var uses = new List<UnloadedUse>();
        foreach (var project in projects.Where(project => dependents.Contains(project) && !reached.Contains(project)))
        {
            var counts = Files(project.Directory, ".cs", dir => !directories.Contains(dir))
                .Select(file => Mentions(file, name)).Where(count => count > 0).ToList();
            if (counts.Count > 0)
            {
                uses.Add(new UnloadedUse(project.Path, counts.Sum(), counts.Count));
            }
        }
        return uses;
    }

    static HashSet<Project> Closure(IEnumerable<Project> start, Func<Project, IEnumerable<Project>> next)
    {
        var seen = new HashSet<Project>(ReferenceEqualityComparer.Instance);
        var queue = new Queue<Project>(start);
        while (queue.TryDequeue(out var project))
        {
            if (seen.Add(project))
            {
                foreach (var other in next(project))
                {
                    queue.Enqueue(other);
                }
            }
        }
        return seen;
    }

    // A clone or a worktree, but not a submodule, whose .git file points into .git/modules: the repository around it
    // is where its code is used.
    static bool IsCheckout(string directory)
    {
        var git = Path.Combine(directory, ".git");
        try
        {
            return Directory.Exists(git)
                || (File.Exists(git) && !File.ReadAllText(git).Contains("/modules/", StringComparison.Ordinal));
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    static bool IsUnder(string file, string directory) =>
        file.StartsWith(Path.EndsInDirectorySeparator(directory) ? directory : directory + Path.DirectorySeparatorChar, StringComparison.Ordinal);

    static List<string> Files(string root, string extension, Func<string, bool> enter)
    {
        var files = new List<string>();
        var options = new EnumerationOptions { IgnoreInaccessible = true, AttributesToSkip = FileAttributes.ReparsePoint };
        var queue = new Queue<string>([root]);
        while (queue.TryDequeue(out var directory))
        {
            try
            {
                files.AddRange(Directory.EnumerateFiles(directory, "*", options)
                    .Where(file => file.EndsWith(extension, StringComparison.OrdinalIgnoreCase)));
                foreach (var child in Directory.EnumerateDirectories(directory, "*", options))
                {
                    var name = Path.GetFileName(child);
                    if (!name.StartsWith('.') && !SkippedDirectories.Contains(name) && enter(child))
                    {
                        queue.Enqueue(child);
                    }
                }
            }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException)
            {
                // Gone or unreadable meanwhile: the check is advice, so it goes on with the rest.
            }
        }
        return files;
    }

    static Project? Read(string path)
    {
        try
        {
            var elements = XDocument.Load(path).Descendants().ToList();
            var references = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var element in elements)
            {
                var include = element.Attribute("Include")?.Value ?? "";
                switch (element.Name.LocalName)
                {
                    case "ProjectReference":
                        references.UnionWith(include.Split(';', StringSplitOptions.TrimEntries).Select(FileName));
                        break;
                    case "Reference":  // "L" or "L, Version=1.0.0.0, ..."
                        references.Add(include.Split(',')[0].Trim() + ".dll");
                        break;
                    case "HintPath":
                        references.Add(FileName(element.Value.Trim()));
                        break;
                }
            }
            var assembly = elements.FirstOrDefault(element => element.Name.LocalName == "AssemblyName")?.Value.Trim();
            if (string.IsNullOrEmpty(assembly) || assembly.Contains("$(", StringComparison.Ordinal))
            {
                assembly = Path.GetFileNameWithoutExtension(path);
            }
            return new Project(path, assembly + ".dll", references);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or XmlException)
        {
            return null;
        }
    }

    static string FileName(string msbuildPath) => msbuildPath[(msbuildPath.LastIndexOfAny(['\\', '/']) + 1)..];

    static int Mentions(string file, string name)
    {
        string text;
        try
        {
            text = File.ReadAllText(file);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException)
        {
            return 0;
        }
        var count = 0;
        for (var at = text.IndexOf(name, StringComparison.Ordinal); at >= 0;
             at = text.IndexOf(name, at + name.Length, StringComparison.Ordinal))
        {
            var end = at + name.Length;
            if ((at == 0 || !RenameCommand.IsIdentifierPart(text, at - 1))
                && (end == text.Length || !RenameCommand.IsIdentifierPart(text, end)))
            {
                count++;
            }
        }
        return count;
    }
}

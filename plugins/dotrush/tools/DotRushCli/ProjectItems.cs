using System.Runtime.Versioning;
using System.Text.RegularExpressions;
using System.Xml;
using System.Xml.Linq;

namespace DotRushCli;

// Finds the csproj lines that name a source file, for a type whose file still has its old name after a rename.
[UnsupportedOSPlatform("windows")]
public static class ProjectItems
{
    // Whether text declares the type name.
    public static bool Declares(string text, string name) => Regex.IsMatch(
        text, $@"\b(?:class|struct|interface|record|enum|delegate\s+[^;(]+?)\s+@?{Regex.Escape(name)}(?![\w])");

    // "<csproj>:<line>: <the line>" for each item (Compile Include, Update, Remove, DependentUpon) that names file. A path
    // built from an MSBuild property cannot be resolved without MSBuild, so there the file name alone decides.
    public static IEnumerable<string> Naming(IEnumerable<string> projectFiles, string file)
    {
        foreach (var project in projectFiles)
        {
            var lines = new SortedSet<int>();
            string[] text;
            try
            {
                text = File.ReadAllLines(project);
                foreach (var element in XDocument.Load(project, LoadOptions.SetLineInfo).Descendants())
                {
                    var directory = Path.GetDirectoryName(project)!;
                    foreach (var attribute in element.Attributes().Where(a => a.Name.LocalName is "Include" or "Update" or "Remove"))
                    {
                        if (attribute.Value.Split(';').Any(path => IsFile(directory, path, file)))
                        {
                            lines.Add(((IXmlLineInfo)attribute).LineNumber);
                        }
                    }
                    // Relative to the folder of the item it is in.
                    if (element.Name.LocalName == "DependentUpon"
                        && IsFile(directory, FolderOf(element.Parent?.Attribute("Include")?.Value ?? "") + element.Value, file))
                    {
                        lines.Add(((IXmlLineInfo)element).LineNumber);
                    }
                }
            }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException or XmlException)
            {
                continue;
            }
            foreach (var line in lines)
            {
                yield return $"{project}:{line}: {text[line - 1].Trim()}";
            }
        }
    }

    static string FolderOf(string path) => path[..(path.LastIndexOfAny(['\\', '/']) + 1)];

    static bool IsFile(string directory, string msbuildPath, string file)
    {
        var path = msbuildPath.Trim().Replace('\\', '/');
        return path.Contains("$(", StringComparison.Ordinal)
            ? path[(path.LastIndexOf('/') + 1)..] == Path.GetFileName(file)
            : path.Length > 0 && Path.GetFullPath(path, directory) == file;
    }
}

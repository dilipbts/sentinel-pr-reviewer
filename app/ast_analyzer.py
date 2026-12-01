import tree_sitter_python as tspython
from tree_sitter import Language, Parser
from app.github_client import fetch_file_content, fetch_repo_tree

PY_LANGUAGE = Language(tspython.language())
parser = Parser(PY_LANGUAGE)


def extract_defined_symbols(source_code: str) -> list[dict]:
    tree = parser.parse(source_code.encode("utf-8"))
    symbols = []

    def walk(node):
        if node.type in ("function_definition", "class_definition"):
            name_node = node.child_by_field_name("name")
            if name_node:
                symbols.append({
                    "type": "function" if node.type == "function_definition" else "class",
                    "name": name_node.text.decode("utf-8"),
                    "start_line": node.start_point[0] + 1,
                    "end_line": node.end_point[0] + 1,
                })
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    return symbols


def find_call_sites(source_code: str, target_symbols: set[str]) -> list[dict]:
    tree = parser.parse(source_code.encode("utf-8"))
    matches = []

    def walk(node):
        if node.type == "call":
            func_node = node.child_by_field_name("function")
            if func_node:
                call_name = func_node.text.decode("utf-8").split(".")[-1]
                if call_name in target_symbols:
                    matches.append({
                        "symbol": call_name,
                        "line": node.start_point[0] + 1,
                        "snippet": node.text.decode("utf-8").splitlines()[0],
                    })
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    return matches


async def analyze_blast_radius(
    repo_full_name: str, head_sha: str, parsed_files: list[dict]
) -> dict:
    changed_py_files = [
        f["file_path"] for f in parsed_files if f["file_path"].endswith(".py")
    ]
    if not changed_py_files:
        return {"defined_symbols": {}, "impacted_callers": []}

    defined_by_file = {}
    all_target_symbols = set()

    for path in changed_py_files:
        content = await fetch_file_content(repo_full_name, path, head_sha)
        symbols = extract_defined_symbols(content)
        defined_by_file[path] = symbols
        for sym in symbols:
            all_target_symbols.add(sym["name"])

    if not all_target_symbols:
        return {"defined_symbols": defined_by_file, "impacted_callers": []}

    repo_py_files = await fetch_repo_tree(repo_full_name, head_sha)
    impacted_callers = []

    for repo_file in repo_py_files:
        if repo_file in changed_py_files:
            continue
        content = await fetch_file_content(repo_full_name, repo_file, head_sha)
        call_sites = find_call_sites(content, all_target_symbols)
        if call_sites:
            impacted_callers.append({
                "file_path": repo_file,
                "call_sites": call_sites,
            })

    return {
        "defined_symbols": defined_by_file,
        "impacted_callers": impacted_callers,
    }
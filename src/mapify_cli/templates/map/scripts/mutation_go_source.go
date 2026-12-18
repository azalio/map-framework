package main

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/build"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode"
)

type request struct {
	Files     []string
	Tests     []string
	TestFiles []string
}

type boundary struct {
	Line        int
	Column      int
	Op          string
	Replacement string
	Kind        string
	Function    string
}

type inspection struct {
	Operators       map[string][]boundary
	Assertions      map[string]map[int]bool
	DiscoveredTests map[string][]string
	TestParseErrors map[string]string
}

func unwrapParen(expr ast.Expr) ast.Expr {
	for {
		paren, ok := expr.(*ast.ParenExpr)
		if !ok {
			return expr
		}
		expr = paren.X
	}
}

func isErrNilComparison(bin *ast.BinaryExpr) bool {
	xIdent, xOk := unwrapParen(bin.X).(*ast.Ident)
	yIdent, yOk := unwrapParen(bin.Y).(*ast.Ident)
	if !xOk || !yOk {
		return false
	}
	return (xIdent.Name == "err" && yIdent.Name == "nil") || (xIdent.Name == "nil" && yIdent.Name == "err")
}

func exprTypeName(expr ast.Expr) string {
	switch v := expr.(type) {
	case *ast.Ident:
		return v.Name
	case *ast.StarExpr:
		return "*" + exprTypeName(v.X)
	case *ast.IndexExpr:
		return exprTypeName(v.X)
	case *ast.IndexListExpr:
		return exprTypeName(v.X)
	case *ast.SelectorExpr:
		return exprTypeName(v.X) + "." + v.Sel.Name
	default:
		return "recv"
	}
}

func testingParamIdent(fn *ast.FuncDecl, file *ast.File) (*ast.Ident, bool) {
	if fn.Recv != nil || fn.Body == nil || fn.Type == nil || fn.Type.Params == nil || len(fn.Type.Params.List) != 1 {
		return nil, false
	}
	param := fn.Type.Params.List[0]
	ptr, ok := param.Type.(*ast.StarExpr)
	if !ok || len(param.Names) != 1 {
		return nil, false
	}
	typ, ok := ptr.X.(*ast.SelectorExpr)
	if !ok || typ.Sel.Name != "T" {
		return nil, false
	}
	pkg, ok := typ.X.(*ast.Ident)
	if !ok {
		return nil, false
	}
	for _, imp := range file.Imports {
		name, _ := strconv.Unquote(imp.Path.Value)
		if name == "testing" && ((imp.Name == nil && pkg.Name == "testing") || (imp.Name != nil && imp.Name.Name == pkg.Name)) {
			return param.Names[0], true
		}
	}
	return nil, false
}

func isTestingTFunc(fn *ast.FuncDecl, file *ast.File) bool {
	_, ok := testingParamIdent(fn, file)
	return ok
}

func inspectTest(fn *ast.FuncDecl, file *ast.File, fs *token.FileSet) map[int]bool {
	logCalls := map[int]int{}
	lines := inspectTestBody(fn, file, fs, logCalls)
	// Logs in any sibling callback can share an assertion's physical line.
	for line := range lines {
		if logCalls[line] != 1 {
			delete(lines, line)
		}
	}
	return lines
}

func inspectTestBody(fn *ast.FuncDecl, file *ast.File, fs *token.FileSet, logCalls map[int]int) map[int]bool {
	lines := map[int]bool{}
	paramIdent, ok := testingParamIdent(fn, file)
	if !ok {
		return lines
	}
	children := map[int]bool{}
	runs := map[ast.Node]bool{}
	receivers := map[*ast.Ident]bool{}
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		if _, closure := n.(*ast.FuncLit); closure {
			return false
		}
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		sel, ok := call.Fun.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		recv, ok := sel.X.(*ast.Ident)
		if !ok || recv.Obj != paramIdent.Obj {
			return true
		}
		receivers[recv] = true
		line := fs.PositionFor(sel.Pos(), false).Line
		switch sel.Sel.Name {
		case "Run":
			// Inspect only a direct t.Run callback with its own *testing.T.
			// Keep arbitrary closures and shadowed receivers out of the evidence.
			if len(call.Args) == 2 {
				if child, ok := unwrapParen(call.Args[1]).(*ast.FuncLit); ok {
					runs[call], runs[child] = true, true
					callback := &ast.FuncDecl{Type: child.Type, Body: child.Body}
					for n := range inspectTestBody(callback, file, fs, logCalls) {
						children[n] = true
					}
				}
			}
		case "Error", "Errorf", "Fatal", "Fatalf":
			lines[line] = true
			logCalls[line]++
		case "Log", "Logf", "Fail", "FailNow", "Skip", "Skipf":
			logCalls[line]++
		}
		return true
	})
	// A helper can report its caller's line. Once the test passes or captures
	// t, a line shared with another call no longer identifies the error method.
	escapes := false
	calls := map[int]int{}
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		switch v := n.(type) {
		case *ast.FuncLit:
			// A subtest checks its own helpers and receiver escapes.
			return !runs[v]
		case *ast.Ident:
			if v.Obj == paramIdent.Obj && !receivers[v] {
				escapes = true
			}
		case *ast.CallExpr:
			// The Run wrapper spans the callback, but cannot itself emit
			// assertion evidence on each line of the callback.
			if runs[v] {
				return true
			}
			first, last := fs.PositionFor(v.Pos(), false).Line, fs.PositionFor(v.End(), false).Line
			for line := first; line <= last; line++ {
				if lines[line] || children[line] {
					calls[line]++
				}
			}
		}
		return true
	})
	for line := range lines {
		if escapes && calls[line] != 1 {
			delete(lines, line)
		}
	}
	// Validate helpers in each callback independently of parent escapes.
	for line := range children {
		if !escapes || calls[line] == 0 {
			lines[line] = true
		}
	}
	return lines
}

func inspect(req request) (inspection, error) {
	out := inspection{
		Operators:       map[string][]boundary{},
		Assertions:      map[string]map[int]bool{},
		DiscoveredTests: map[string][]string{},
		TestParseErrors: map[string]string{},
	}
	fs := token.NewFileSet()
	for _, path := range req.Files {
		file, err := parser.ParseFile(fs, path, nil, parser.SkipObjectResolution)
		if err != nil {
			return out, err
		}
		type scopeFrame struct {
			isScope bool
		}
		var frames []scopeFrame
		scopes := []string{"<package>"}
		ast.Inspect(file, func(n ast.Node) bool {
			if n == nil {
				if len(frames) > 0 {
					top := frames[len(frames)-1]
					frames = frames[:len(frames)-1]
					if top.isScope && len(scopes) > 1 {
						scopes = scopes[:len(scopes)-1]
					}
				}
				return true
			}
			isScope := false
			switch node := n.(type) {
			case *ast.FuncDecl:
				line := fs.PositionFor(node.Pos(), false).Line
				name := fmt.Sprintf("%s@%d", node.Name.Name, line)
				if node.Recv != nil && len(node.Recv.List) > 0 {
					name = fmt.Sprintf("(%s).%s@%d", exprTypeName(node.Recv.List[0].Type), node.Name.Name, line)
				}
				scopes = append(scopes, name)
				isScope = true
			case *ast.FuncLit:
				line := fs.PositionFor(node.Pos(), false).Line
				scopes = append(scopes, fmt.Sprintf("%s.func@%d", scopes[len(scopes)-1], line))
				isScope = true
			case *ast.BinaryExpr:
				var rep, kind string
				switch node.Op {
				case token.LSS:
					rep, kind = "<=", "boundary"
				case token.LEQ:
					rep, kind = "<", "boundary"
				case token.GTR:
					rep, kind = ">=", "boundary"
				case token.GEQ:
					rep, kind = ">", "boundary"
				case token.EQL:
					if !isErrNilComparison(node) {
						rep, kind = "!=", "equality"
					}
				case token.NEQ:
					if !isErrNilComparison(node) {
						rep, kind = "==", "equality"
					}
				}
				if rep != "" {
					pos := fs.PositionFor(node.OpPos, false)
					out.Operators[path] = append(out.Operators[path], boundary{
						Line:        pos.Line,
						Column:      pos.Column,
						Op:          node.Op.String(),
						Replacement: rep,
						Kind:        kind,
						Function:    scopes[len(scopes)-1],
					})
				}
			case *ast.ReturnStmt:
				for _, res := range node.Results {
					ident, ok := unwrapParen(res).(*ast.Ident)
					if ok && (ident.Name == "true" || ident.Name == "false") {
						rep := "false"
						if ident.Name == "false" {
							rep = "true"
						}
						pos := fs.PositionFor(ident.Pos(), false)
						out.Operators[path] = append(out.Operators[path], boundary{
							Line:        pos.Line,
							Column:      pos.Column,
							Op:          ident.Name,
							Replacement: rep,
							Kind:        "bool_return",
							Function:    scopes[len(scopes)-1],
						})
					}
				}
			}
			frames = append(frames, scopeFrame{isScope: isScope})
			return true
		})
		ops := out.Operators[path]
		if ops == nil {
			ops = []boundary{}
		}
		sort.SliceStable(ops, func(i, j int) bool {
			if ops[i].Line != ops[j].Line {
				return ops[i].Line < ops[j].Line
			}
			return ops[i].Column < ops[j].Column
		})
		out.Operators[path] = ops
	}
	for _, sel := range req.Tests {
		path, name, _ := strings.Cut(sel, "::")
		active, err := build.Default.MatchFile(filepath.Dir(path), filepath.Base(path))
		if err != nil {
			return out, err
		}
		if !active {
			return out, fmt.Errorf("selected Go file is excluded by build constraints: %s", path)
		}
		file, err := parser.ParseFile(fs, path, nil, 0)
		if err != nil {
			return out, err
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if ok && fn.Name.Name == name && fn.Recv == nil {
				out.Assertions[sel] = inspectTest(fn, file, fs)
				break
			}
		}
		if out.Assertions[sel] == nil {
			return out, fmt.Errorf("selected test %s is absent from %s", name, path)
		}
	}
	for _, path := range req.TestFiles {
		active, err := build.Default.MatchFile(filepath.Dir(path), filepath.Base(path))
		if err != nil {
			out.TestParseErrors[path] = err.Error()
			continue
		}
		if !active {
			continue
		}
		file, err := parser.ParseFile(fs, path, nil, 0)
		if err != nil {
			out.TestParseErrors[path] = err.Error()
			continue
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || !isTestingTFunc(fn, file) {
				continue
			}
			name := fn.Name.Name
			if !strings.HasPrefix(name, "Test") {
				continue
			}
			if len(name) > 4 && unicode.IsLower(rune(name[4])) {
				continue
			}
			sel := path + "::" + name
			out.DiscoveredTests[path] = append(out.DiscoveredTests[path], sel)
			out.Assertions[sel] = inspectTest(fn, file, fs)
		}
	}
	return out, nil
}

func main() {
	data, err := os.ReadFile(os.Args[1])
	var req request
	var out inspection
	if err == nil {
		err = json.Unmarshal(data, &req)
	}
	if err == nil {
		out, err = inspect(req)
	}
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(out)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

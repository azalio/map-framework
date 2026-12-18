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

// A Go test log identifies only a source line. Count possible output sites
// across the entire selected test, even when a sibling has no assertions.
type testEvidence struct {
	lines         map[int]bool
	outputs       map[int]int
	visited       map[*ast.BlockStmt]bool
	testingParams map[*ast.Object]bool
	reassigned    map[*ast.Object]bool
}

func inspectTest(fn *ast.FuncDecl, file *ast.File, fs *token.FileSet) map[int]bool {
	evidence := testEvidence{
		lines: map[int]bool{}, outputs: map[int]int{},
		visited: map[*ast.BlockStmt]bool{}, testingParams: map[*ast.Object]bool{},
		reassigned: map[*ast.Object]bool{},
	}
	if isTestingTFunc(fn, file) {
		evidence.inspectBody(fn, fs)
	}
	for line := range evidence.lines {
		if evidence.outputs[line] != 1 {
			delete(evidence.lines, line)
		}
	}
	return evidence.lines
}

// Recognize local function literals bound by := or var in the same file.
func (e *testEvidence) callbackExpr(arg ast.Expr) ast.Expr {
	expr := unwrapParen(arg)
	if name, ok := expr.(*ast.Ident); ok && name.Obj != nil {
		// A mutable binding does not establish which function ran.
		if e.reassigned[name.Obj] {
			return nil
		}
		switch decl := name.Obj.Decl.(type) {
		case *ast.AssignStmt:
			for i, lhs := range decl.Lhs {
				if i >= len(decl.Rhs) {
					continue
				}
				if id, ok := lhs.(*ast.Ident); ok && id.Obj == name.Obj {
					return unwrapParen(decl.Rhs[i])
				}
			}
		case *ast.ValueSpec:
			for i, id := range decl.Names {
				if id.Obj == name.Obj && i < len(decl.Values) {
					return unwrapParen(decl.Values[i])
				}
			}
		}
	}
	return expr
}

// Resolve only literal callbacks and functions declared in this parsed file.
// Named callbacks in another file have a different source location.
func (e *testEvidence) runCallback(arg ast.Expr) *ast.FuncDecl {
	switch child := e.callbackExpr(arg).(type) {
	case *ast.FuncLit:
		return &ast.FuncDecl{Type: child.Type, Body: child.Body}
	case *ast.Ident:
		if child.Obj != nil {
			fn, _ := child.Obj.Decl.(*ast.FuncDecl)
			return fn
		}
	}
	return nil
}

// A locally bound helper can use the enclosing test's receiver without
// passing it at the call site. A failure from that helper is not direct.
func (e *testEvidence) closureMayReport(call *ast.CallExpr) bool {
	expr := e.callbackExpr(call.Fun)
	if expr == nil {
		return true
	}
	fn, ok := expr.(*ast.FuncLit)
	if !ok {
		return false
	}
	fails, logs, helper := false, false, false
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		sel, ok := n.(*ast.SelectorExpr)
		if !ok {
			return !fails
		}
		if recv, ok := unwrapParen(sel.X).(*ast.Ident); ok && e.testingParams[recv.Obj] {
			switch sel.Sel.Name {
			case "Error", "Errorf", "Fatal", "Fatalf", "Fail", "FailNow":
				fails = true
			case "Log", "Logf", "Skip", "Skipf":
				logs = true
			case "Helper":
				helper = true
			}
		}
		return !fails
	})
	return fails || (helper && logs)
}

func (e *testEvidence) inspectBody(fn *ast.FuncDecl, fs *token.FileSet) {
	if fn.Body == nil || fn.Type.Params == nil || len(fn.Type.Params.List) != 1 || e.visited[fn.Body] {
		return
	}
	// A repeated or recursive callback has the same physical output sites.
	e.visited[fn.Body] = true
	// The root signature was checked above. For Run, the Go compiler
	// requires func(*testing.T), including aliases and unnamed parameters.
	names := fn.Type.Params.List[0].Names
	if len(names) == 1 && names[0].Obj != nil {
		e.testingParams[names[0].Obj] = true
	}
	// Obj.Decl points at the initializer even when a later assignment
	// changes the callback. Collect writes before following any callbacks.
	markWrite := func(expr ast.Expr, decl ast.Node) {
		if id, ok := unwrapParen(expr).(*ast.Ident); ok && id.Obj != nil && id.Obj.Decl != decl {
			e.reassigned[id.Obj] = true
		}
	}
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		switch v := n.(type) {
		case *ast.AssignStmt:
			for _, lhs := range v.Lhs {
				markWrite(lhs, v)
			}
		case *ast.RangeStmt:
			if v.Tok == token.ASSIGN {
				markWrite(v.Key, v)
				markWrite(v.Value, v)
			}
		case *ast.UnaryExpr:
			if v.Op == token.AND {
				markWrite(v.X, v)
			}
		}
		return true
	})
	receivers := map[*ast.Ident]bool{}
	direct := map[*ast.CallExpr]bool{}
	children := map[*ast.BlockStmt]bool{}
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		if _, closure := n.(*ast.FuncLit); closure {
			return false
		}
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		sel, ok := unwrapParen(call.Fun).(*ast.SelectorExpr)
		if !ok {
			return true
		}
		recv, ok := unwrapParen(sel.X).(*ast.Ident)
		if !ok || !e.testingParams[recv.Obj] {
			return true
		}
		receivers[recv] = true
		direct[call] = true
		line := fs.PositionFor(sel.Sel.Pos(), false).Line
		switch sel.Sel.Name {
		case "Run":
			if len(call.Args) == 2 {
				if child := e.runCallback(call.Args[1]); child != nil {
					children[child.Body] = true
					e.inspectBody(child, fs)
				}
			}
		case "Error", "Errorf", "Fatal", "Fatalf":
			// Both a callback and its captured parent map to this selector.
			e.lines[line] = true
			e.outputs[line]++
		case "Log", "Logf", "Fail", "FailNow", "Skip", "Skipf", "SkipNow":
			e.outputs[line]++
		}
		return true
	})
	// A helper can report its caller's line. Keep each receiver's escape
	// analysis local but propagate ambiguous lines to all sibling callbacks.
	escapes := false
	var calls []*ast.CallExpr
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		switch v := n.(type) {
		case *ast.FuncLit:
			return !children[v.Body]
		case *ast.Ident:
			if e.testingParams[v.Obj] && !receivers[v] {
				escapes = true
			}
		case *ast.CallExpr:
			if !direct[v] {
				calls = append(calls, v)
			}
		}
		return true
	})
	for _, call := range calls {
		if !escapes && !e.closureMayReport(call) {
			continue
		}
		first, last := fs.PositionFor(call.Pos(), false).Line, fs.PositionFor(call.End(), false).Line
		for line := first; line <= last; line++ {
			e.outputs[line]++
		}
	}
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

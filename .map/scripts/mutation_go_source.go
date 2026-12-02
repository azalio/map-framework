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
	"strconv"
	"strings"
)

type request struct {
	Files []string
	Tests []string
}

type boundary struct {
	Line   int
	Column int
	Op     string
}

type inspection struct {
	Operators  map[string][]boundary
	Assertions map[string]map[int]bool
}

func inspectTest(fn *ast.FuncDecl, file *ast.File, fs *token.FileSet) map[int]bool {
	lines := map[int]bool{}
	if fn.Recv != nil || fn.Body == nil || len(fn.Type.Params.List) != 1 {
		return lines
	}
	param := fn.Type.Params.List[0]
	ptr, ok := param.Type.(*ast.StarExpr)
	if !ok || len(param.Names) != 1 {
		return lines
	}
	typ, ok := ptr.X.(*ast.SelectorExpr)
	if !ok || typ.Sel.Name != "T" {
		return lines
	}
	pkg, ok := typ.X.(*ast.Ident)
	if !ok {
		return lines
	}
	testingImport := false
	for _, imp := range file.Imports {
		name, _ := strconv.Unquote(imp.Path.Value)
		if name == "testing" && ((imp.Name == nil && pkg.Name == "testing") || (imp.Name != nil && imp.Name.Name == pkg.Name)) {
			testingImport = true
		}
	}
	if !testingImport {
		return lines
	}
	logCalls := map[int]int{}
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
		if !ok || recv.Obj != param.Names[0].Obj {
			return true
		}
		receivers[recv] = true
		line := fs.PositionFor(sel.Pos(), false).Line
		switch sel.Sel.Name {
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
		case *ast.Ident:
			if v.Obj == param.Names[0].Obj && !receivers[v] {
				escapes = true
			}
		case *ast.CallExpr:
			first, last := fs.PositionFor(v.Pos(), false).Line, fs.PositionFor(v.End(), false).Line
			for line := first; line <= last; line++ {
				if lines[line] {
					calls[line]++
				}
			}
		}
		return true
	})
	for line := range lines {
		if logCalls[line] != 1 || (escapes && calls[line] != 1) {
			delete(lines, line)
		}
	}
	return lines
}

func inspect(req request) (inspection, error) {
	out := inspection{map[string][]boundary{}, map[string]map[int]bool{}}
	fs := token.NewFileSet()
	for _, path := range req.Files {
		file, err := parser.ParseFile(fs, path, nil, parser.SkipObjectResolution)
		if err != nil {
			return out, err
		}
		ast.Inspect(file, func(n ast.Node) bool {
			bin, ok := n.(*ast.BinaryExpr)
			if ok && (bin.Op == token.LSS || bin.Op == token.LEQ || bin.Op == token.GTR || bin.Op == token.GEQ) {
				pos := fs.PositionFor(bin.OpPos, false)
				out.Operators[path] = append(out.Operators[path], boundary{pos.Line, pos.Column, bin.Op.String()})
			}
			return true
		})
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

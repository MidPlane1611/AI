//go:build windows

package main

import (
	"embed"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

//go:embed app.py
var embedded embed.FS

const appName = "Project AI"

var (
	user32      = syscall.NewLazyDLL("user32.dll")
	messageBoxW = user32.NewProc("MessageBoxW")
)

func showError(message string) {
	title, _ := syscall.UTF16PtrFromString(appName)
	body, _ := syscall.UTF16PtrFromString(message)
	messageBoxW.Call(0, uintptr(unsafe.Pointer(body)), uintptr(unsafe.Pointer(title)), uintptr(0x10))
}

func rootDir() (string, error) {
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		var err error
		base, err = os.UserConfigDir()
		if err != nil {
			return "", err
		}
	}
	root := filepath.Join(base, "ProjectAI")
	for _, name := range []string{"Desktop", "data", "Sandbox", "Chats", "Models", "logs"} {
		if err := os.MkdirAll(filepath.Join(root, name), 0755); err != nil {
			return "", err
		}
	}
	return root, nil
}

func extractApp(root string) error {
	data, err := fs.ReadFile(embedded, "app.py")
	if err != nil {
		return err
	}
	dst := filepath.Join(root, "Desktop", "app.py")
	if old, err := os.ReadFile(dst); err == nil && string(old) == string(data) {
		return nil
	}
	tmp := dst + ".tmp"
	if err := os.WriteFile(tmp, data, 0644); err != nil {
		return err
	}
	return os.Rename(tmp, dst)
}

func logLine(root, text string) {
	path := filepath.Join(root, "logs", "launcher.log")
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return
	}
	defer f.Close()
	fmt.Fprintf(f, "%s %s\n", time.Now().Format(time.RFC3339), text)
}

func pythonWorks(path string) bool {
	cmd := exec.Command(path, "-c", "import sys, tkinter; sys.exit(0 if sys.version_info >= (3,10) else 7)")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	return cmd.Run() == nil
}

func candidates() []string {
	var result []string
	add := func(p string) {
		if p == "" {
			return
		}
		for _, old := range result {
			if strings.EqualFold(old, p) {
				return
			}
		}
		result = append(result, p)
	}
	for _, name := range []string{"python.exe", "python3.exe", "py.exe"} {
		if p, err := exec.LookPath(name); err == nil {
			add(p)
		}
	}
	bases := []string{
		os.Getenv("LOCALAPPDATA"),
		os.Getenv("PROGRAMFILES"),
		os.Getenv("PROGRAMFILES(X86)"),
	}
	for _, base := range bases {
		if base == "" {
			continue
		}
		for _, sub := range []string{"Python", "Programs\\Python", "Python\\PythonCore"} {
			dir := filepath.Join(base, sub)
			entries, err := os.ReadDir(dir)
			if err != nil {
				continue
			}
			for _, entry := range entries {
				if !entry.IsDir() {
					continue
				}
				for _, exe := range []string{"python.exe", "pythonw.exe"} {
					add(filepath.Join(dir, entry.Name(), exe))
				}
			}
			for _, exe := range []string{"python.exe", "pythonw.exe"} {
				add(filepath.Join(dir, exe))
			}
		}
	}
	return result
}

func locatePython() (string, string, error) {
	for _, candidate := range candidates() {
		if !strings.EqualFold(filepath.Base(candidate), "pythonw.exe") && pythonWorks(candidate) {
			pythonw := filepath.Join(filepath.Dir(candidate), "pythonw.exe")
			if st, err := os.Stat(pythonw); err == nil && !st.IsDir() {
				return candidate, pythonw, nil
			}
			return candidate, candidate, nil
		}
	}
	return "", "", fmt.Errorf("Не найден Python 3.10+ с поддержкой Tkinter. Установи обычный CPython с компонентом Tcl/Tk и запусти Project AI снова.")
}

func run() error {
	root, err := rootDir()
	if err != nil {
		return fmt.Errorf("Не удалось подготовить локальные папки: %w", err)
	}
	logLine(root, "Project AI native desktop launcher started")
	if err := extractApp(root); err != nil {
		return fmt.Errorf("Не удалось извлечь приложение: %w", err)
	}
	python, pythonw, err := locatePython()
	if err != nil {
		logLine(root, "Python lookup failed: "+err.Error())
		return err
	}
	appPath := filepath.Join(root, "Desktop", "app.py")
	logLine(root, "Python runtime: "+python)
	logLine(root, "Starting Tkinter desktop UI; no browser or local UI web server")
	cmd := exec.Command(pythonw, appPath)
	cmd.Dir = filepath.Join(root, "Desktop")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	if err := cmd.Start(); err != nil {
		logLine(root, "Python UI start failed: "+err.Error())
		return fmt.Errorf("Не удалось запустить окно Project AI: %w", err)
	}
	logLine(root, fmt.Sprintf("Tkinter UI started, PID=%d", cmd.Process.Pid))
	// The GUI process owns its lifetime; the launcher exits immediately.
	return nil
}

func main() {
	if err := run(); err != nil {
		showError(err.Error())
	}
}

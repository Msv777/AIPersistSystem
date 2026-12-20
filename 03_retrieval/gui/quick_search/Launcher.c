#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <windows.h>
#include <objbase.h>
#include <shobjidl.h>
#include <stdio.h>
#include <wchar.h>

static void ShowError(const wchar_t *message)
{
    MessageBoxW(NULL, message, L"AIRecall", MB_OK | MB_ICONERROR);
}

static BOOL FileExistsW(const wchar_t *path)
{
    DWORD attrs = GetFileAttributesW(path);
    return attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0;
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, PWSTR lpCmdLine, int nCmdShow)
{
    (void)hInstance;
    (void)hPrevInstance;
    (void)lpCmdLine;
    (void)nCmdShow;

    wchar_t linkPath[MAX_PATH] = {0};
    DWORD len = GetModuleFileNameW(NULL, linkPath, MAX_PATH);
    if (len == 0 || len >= MAX_PATH - 4)
    {
        ShowError(L"Cannot resolve launcher path.");
        return 1;
    }

    wchar_t *slash = wcsrchr(linkPath, L'\\');
    wchar_t *dot = wcsrchr(linkPath, L'.');
    if (dot != NULL && (slash == NULL || dot > slash))
    {
        wcscpy_s(dot, MAX_PATH - (size_t)(dot - linkPath), L".lnk");
    }
    else
    {
        wcscat_s(linkPath, MAX_PATH, L".lnk");
    }

    if (!FileExistsW(linkPath))
    {
        wchar_t msg[MAX_PATH + 96];
        swprintf_s(msg, _countof(msg), L"Cannot find the shortcut next to the launcher: %ls", linkPath);
        ShowError(msg);
        return 1;
    }

    HRESULT hrInit = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    if (FAILED(hrInit))
    {
        ShowError(L"Failed to initialize COM.");
        return 1;
    }

    IShellLinkW *shellLink = NULL;
    IPersistFile *persistFile = NULL;
    wchar_t target[MAX_PATH] = {0};
    wchar_t workdir[MAX_PATH] = {0};
    wchar_t args[2048] = {0};

    HRESULT hr = CoCreateInstance(&CLSID_ShellLink, NULL, CLSCTX_INPROC_SERVER, &IID_IShellLinkW, (void **)&shellLink);
    if (SUCCEEDED(hr))
    {
        hr = IShellLinkW_QueryInterface(shellLink, &IID_IPersistFile, (void **)&persistFile);
    }
    if (SUCCEEDED(hr))
    {
        hr = IPersistFile_Load(persistFile, linkPath, STGM_READ);
    }
    if (SUCCEEDED(hr))
    {
        hr = IShellLinkW_GetPath(shellLink, target, MAX_PATH, NULL, 0);
    }
    if (SUCCEEDED(hr))
    {
        if (FAILED(IShellLinkW_GetWorkingDirectory(shellLink, workdir, MAX_PATH)))
            workdir[0] = L'\0';
        if (FAILED(IShellLinkW_GetArguments(shellLink, args, _countof(args))))
            args[0] = L'\0';
    }

    if (persistFile != NULL)
        IPersistFile_Release(persistFile);
    if (shellLink != NULL)
        IShellLinkW_Release(shellLink);
    CoUninitialize();

    if (FAILED(hr) || target[0] == L'\0' || !FileExistsW(target))
    {
        wchar_t msg[MAX_PATH + 96];
        swprintf_s(msg, _countof(msg), L"Cannot find AIRecall target in %ls", linkPath);
        ShowError(msg);
        return 1;
    }

    wchar_t fallbackDir[MAX_PATH] = {0};
    const wchar_t *launchDir = NULL;
    if (workdir[0] != L'\0')
    {
        launchDir = workdir;
    }
    else
    {
        wcscpy_s(fallbackDir, MAX_PATH, target);
        wchar_t *sep = wcsrchr(fallbackDir, L'\\');
        if (sep == NULL)
            sep = wcsrchr(fallbackDir, L'/');
        if (sep != NULL)
        {
            *sep = L'\0';
            launchDir = fallbackDir;
        }
    }

    wchar_t cmdline[2400];
    if (args[0] != L'\0')
        swprintf_s(cmdline, _countof(cmdline), L"\"%ls\" %ls", target, args);
    else
        swprintf_s(cmdline, _countof(cmdline), L"\"%ls\"", target);

    STARTUPINFOW si;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    PROCESS_INFORMATION pi;
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(target, cmdline, NULL, NULL, FALSE, 0, NULL, launchDir, &si, &pi))
    {
        wchar_t msg[MAX_PATH + 96];
        swprintf_s(msg, _countof(msg), L"Failed to start AIRecall: %ls (error %lu)", target, GetLastError());
        ShowError(msg);
        return 1;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}

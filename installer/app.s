# Windows x64 launcher for the CPython runtime included in the cross-built edition.
.intel_syntax noprefix
.text
.globl start
.seh_proc start
start:
    sub rsp, 104
    .seh_stackalloc 104
    .seh_endprologue
    xor ecx, ecx
    lea rdx, [rip + module_path]
    mov r8d, 32768
    call GetModuleFileNameW
    test eax, eax
    jz bad_path
    lea rax, [rip + module_path]
    mov [rsp+32], rax
    lea rax, [rip + isolate]
    mov [rsp+40], rax
    lea rax, [rip + no_pyc]
    mov [rsp+48], rax
    lea rax, [rip + module_flag]
    mov [rsp+56], rax
    lea rax, [rip + module_name]
    mov [rsp+64], rax
    mov qword ptr [rsp+72], 0
    mov qword ptr [rsp+80], 0
    call GetCommandLineW
    mov rcx, rax
    lea rdx, [rsp+96]
    call CommandLineToArgvW
    mov ecx, 5
    test rax, rax
    jz run_app
    cmp dword ptr [rsp+96], 2
    jl run_app
    mov rdx, [rax+8]
    mov [rsp+72], rdx
    inc ecx
    cmp dword ptr [rsp+96], 3
    jl run_app
    mov rdx, [rax+16]
    mov [rsp+80], rdx
    mov qword ptr [rsp+88], 0
    inc ecx
run_app:
    lea rdx, [rsp+32]
    call Py_Main
    mov ecx, eax
    call ExitProcess
bad_path:
    mov ecx, 1
    call ExitProcess
.seh_endproc
.bss
.p2align 3
module_path: .space 65536

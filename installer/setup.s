# Native Windows x64 bootstrap for the offline wizard. The package is a regular
# ZIP in the read-only data section. Windows 10 1803+ includes System32/tar.exe.
.intel_syntax noprefix
.text
.globl start
.seh_proc start
start:
    sub rsp, 88
    .seh_stackalloc 88
    .seh_endprologue
    mov ecx, 260
    lea rdx, [rip + temp_parent]
    call GetTempPathW
    test eax, eax
    jz error
    cmp eax, 205
    ja error
    lea rcx, [rip + temp_parent]
    lea rdx, [rip + prefix]
    xor r8d, r8d
    lea r9, [rip + workdir]
    call GetTempFileNameW
    test eax, eax
    jz error
    lea rcx, [rip + workdir]
    call DeleteFileW
    lea rcx, [rip + workdir]
    xor edx, edx
    call CreateDirectoryW
    test eax, eax
    jz error
    mov dword ptr [rip + made_temp], 1
    lea rcx, [rip + archive_path]
    lea rdx, [rip + workdir]
    call lstrcpyW
    lea rcx, [rip + archive_path]
    lea rdx, [rip + archive_suffix]
    call lstrcatW
    lea rcx, [rip + archive_path]
    mov edx, 0x40000000
    xor r8d, r8d
    xor r9d, r9d
    mov qword ptr [rsp+32], 1
    mov qword ptr [rsp+40], 128
    mov qword ptr [rsp+48], 0
    call CreateFileW
    cmp rax, -1
    je error
    mov [rsp+56], rax
    mov rcx, rax
    lea rdx, [rip + package_data]
    mov r8d, PACKAGE_SIZE
    lea r9, [rsp+64]
    mov qword ptr [rsp+32], 0
    call WriteFile
    mov [rsp+72], eax
    mov rcx, [rsp+56]
    call CloseHandle
    cmp dword ptr [rsp+72], 0
    je error
    cmp dword ptr [rsp+64], PACKAGE_SIZE
    jne error
    lea rcx, [rip + tar_path]
    mov edx, 260
    call GetSystemDirectoryW
    test eax, eax
    jz error
    cmp eax, 249
    ja error
    lea rcx, [rip + tar_path]
    lea rdx, [rip + tar_suffix]
    call lstrcatW
    lea rcx, [rip + tar_path]
    lea rdx, [rip + extract_command]
    call run_child
    test eax, eax
    jnz error
    lea rcx, [rip + wizard_path]
    lea rdx, [rip + workdir]
    call lstrcpyW
    lea rcx, [rip + wizard_path]
    lea rdx, [rip + wizard_suffix]
    call lstrcatW
    lea rcx, [rip + wizard_path]
    lea rdx, [rip + wizard_command]
    call run_child
    test eax, eax
    jnz error
    mov dword ptr [rip + result], 0
    jmp cleanup
error:
    xor ecx, ecx
    lea rdx, [rip + error_text]
    lea r8, [rip + title]
    mov r9d, 16
    call MessageBoxW
cleanup:
    cmp dword ptr [rip + made_temp], 0
    je exit_setup
    # SHFILEOPSTRUCTW, FO_DELETE, silent cleanup of this one temporary tree.
    lea rcx, [rip + file_op]
    mov dword ptr [rcx+8], 3
    lea rax, [rip + workdir]
    mov [rcx+16], rax
    mov word ptr [rcx+32], 0x614
    call SHFileOperationW
exit_setup:
    mov ecx, [rip + result]
    call ExitProcess
.seh_endproc

# RCX points to the full executable path, RDX to its mutable command line.
.seh_proc run_child
run_child:
    sub rsp, 216
    .seh_stackalloc 216
    .seh_endprologue
    xor r8d, r8d
    xor r9d, r9d
    mov qword ptr [rsp+32], 0
    mov qword ptr [rsp+40], 0x08000000
    mov qword ptr [rsp+48], 0
    lea rax, [rip + workdir]
    mov [rsp+56], rax
    lea rax, [rip + startup]
    mov dword ptr [rax], 104
    mov [rsp+64], rax
    lea rax, [rsp+184]
    mov [rsp+72], rax
    call CreateProcessW
    test eax, eax
    jz child_error
    mov rcx, [rsp+192]
    call CloseHandle
    mov rcx, [rsp+184]
    mov edx, -1
    call WaitForSingleObject
    mov rcx, [rsp+184]
    lea rdx, [rsp+208]
    call GetExitCodeProcess
    test eax, eax
    jz child_error
    mov rcx, [rsp+184]
    call CloseHandle
    mov eax, [rsp+208]
    jmp child_return
child_error:
    mov eax, 1
child_return:
    add rsp, 216
    ret
.seh_endproc
.bss
.p2align 3
temp_parent: .space 524
workdir: .space 524
archive_path: .space 524
tar_path: .space 524
wizard_path: .space 524
made_temp: .space 4
startup: .space 104
file_op: .space 64
.data
result: .long 1

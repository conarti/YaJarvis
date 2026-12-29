import Foundation
import Security

// Fail closed if Keychain is locked or an ACL would require user approval.
// This affects only this helper process, never the user's Keychain settings.
SecKeychainSetUserInteractionAllowed(false)

// Passwords use stdin / a dedicated inherited descriptor, never argv or stdout.
guard CommandLine.arguments.count >= 4 else { exit(64) }
let action = CommandLine.arguments[1]
let service = CommandLine.arguments[2]
let account = CommandLine.arguments[3]
let match: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: service,
    kSecAttrAccount as String: account,
    kSecAttrSynchronizable as String: false
]
if action == "add" {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard data.count >= 32 else { exit(65) }
    var item = match
    item[kSecValueData as String] = data
    item[kSecAttrLabel as String] = "YaJarvis Neon PKI: \(account)"
    let status = SecItemAdd(item as CFDictionary, nil)
    guard status == errSecSuccess else { exit(status == errSecDuplicateItem ? 73 : 74) }
} else if action == "get" || action == "exists" {
    var query = match
    query[kSecReturnData as String] = action == "get"
    var result: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &result)
    if status == errSecItemNotFound { exit(10) }
    guard status == errSecSuccess else { exit(74) }
    if action == "get" {
        guard CommandLine.arguments.count == 5,
              let fd = Int32(CommandLine.arguments[4]), fd >= 3,
              let data = result as? Data else { exit(65) }
        FileHandle(fileDescriptor: fd, closeOnDealloc: true).write(data)
    }
} else {
    exit(64)
}

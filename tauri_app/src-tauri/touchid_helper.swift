import LocalAuthentication
import Foundation

let mode = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "auth"
let reason = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "Unlock Terranix Clockify Dashboard"

let context = LAContext()
var error: NSError?
let canEval = context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error)

if mode == "check" {
    if canEval {
        print("AVAILABLE")
        exit(0)
    } else {
        print("UNAVAILABLE")
        exit(2)
    }
}

guard canEval else {
    fputs("Touch ID / device authentication unavailable\n", stderr)
    exit(2)
}

let sem = DispatchSemaphore(value: 0)
var ok = false
var errMsg = ""

context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { success, evalError in
    ok = success
    if let e = evalError {
        errMsg = e.localizedDescription
    }
    sem.signal()
}

sem.wait()
if ok {
    print("OK")
    exit(0)
} else {
    fputs("\(errMsg)\n", stderr)
    exit(1)
}

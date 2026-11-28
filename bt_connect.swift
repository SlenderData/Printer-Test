// bt_connect.swift — 主动连接已配对的蓝牙打印机并查询 SDP 服务，让 macOS 生成 /dev/cu.<名字> 串口。
// 打印机重启 / 重新配对后，macOS 常常不会自动建串口，跑一下这个就好。
// 用法：swift bt_connect.swift <蓝牙地址，如 00-11-22-33-44-55>（不写则读环境变量 PRINTER_BT_ADDR）
// 退出码：0 已连接并找到 RFCOMM 通道；1 设备未配对 / 连接失败；2 没找到串口服务
import Foundation
import IOBluetooth

let addr = CommandLine.arguments.count > 1 ? CommandLine.arguments[1]
    : (ProcessInfo.processInfo.environment["PRINTER_BT_ADDR"] ?? "00-11-22-33-44-55")
guard let dev = IOBluetoothDevice(addressString: addr), dev.isPaired() else {
    FileHandle.standardError.write("bt_connect: \(addr) 未配对，请先在 系统设置→蓝牙 里配对\n".data(using: .utf8)!)
    exit(1)
}
if !dev.isConnected() {
    let r = dev.openConnection()
    if r != kIOReturnSuccess {
        FileHandle.standardError.write(String(format: "bt_connect: 连接失败 0x%x（打印机开机了吗？）\n", r).data(using: .utf8)!)
        exit(1)
    }
}
_ = dev.performSDPQuery(nil)
RunLoop.current.run(until: Date().addingTimeInterval(4))
for s in (dev.services as? [IOBluetoothSDPServiceRecord]) ?? [] {
    var ch: BluetoothRFCOMMChannelID = 0
    if s.getRFCOMMChannelID(&ch) == kIOReturnSuccess {
        print("bt_connect: 已连接 \(dev.name ?? addr)，RFCOMM 通道 \(ch)")
        exit(0)
    }
}
FileHandle.standardError.write("bt_connect: 已连接但没找到串口（RFCOMM）服务\n".data(using: .utf8)!)
exit(2)

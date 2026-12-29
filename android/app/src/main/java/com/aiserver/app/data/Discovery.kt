package com.aiserver.app.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.SocketTimeoutException

/** LAN auto-discovery: asks Prism servers on the local network for their URL. */
object Discovery {
    private const val PORT = 47819
    private val json = Json { ignoreUnknownKeys = true }

    /** Broadcast a discovery probe; returns candidate base URLs ("https://<ip>"). */
    suspend fun find(timeoutMs: Long = 3500): List<String> = withContext(Dispatchers.IO) {
        val results = linkedSetOf<String>()
        DatagramSocket().use { sock ->
            sock.soTimeout = 400
            sock.broadcast = true
            val msg = "PRISM_DISCOVER_V1".toByteArray()
            runCatching {
                sock.send(
                    DatagramPacket(
                        msg, msg.size,
                        InetAddress.getByName("255.255.255.255"), PORT,
                    )
                )
            }
            val buf = ByteArray(4096)
            val deadline = System.currentTimeMillis() + timeoutMs
            while (System.currentTimeMillis() < deadline) {
                try {
                    val p = DatagramPacket(buf, buf.size)
                    sock.receive(p)
                    val text = String(p.data, 0, p.length)
                    val obj = json.parseToJsonElement(text).jsonObject
                    if (obj["product"]?.jsonPrimitive?.content != "prism") continue
                    obj["ips"]?.jsonArray?.forEach { el ->
                        results += "https://${el.jsonPrimitive.content}"
                    }
                } catch (_: SocketTimeoutException) {
                    // keep listening until deadline
                } catch (_: Exception) {
                    // malformed packet — ignore
                }
            }
        }
        results.toList()
    }
}

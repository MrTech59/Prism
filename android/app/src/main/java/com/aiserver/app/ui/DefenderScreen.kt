package com.aiserver.app.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.QrCodeScanner
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.aiserver.app.data.Api
import com.aiserver.app.data.LoginRequestItem
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

/** "Prism Defender": approve or deny web login requests via QR scan or list. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DefenderScreen(onBack: () -> Unit, tabs: TabActions) {
    var requests by remember { mutableStateOf<List<LoginRequestItem>>(emptyList()) }
    var error by remember { mutableStateOf<String?>(null) }
    var notice by remember { mutableStateOf<String?>(null) }
    var busyId by remember { mutableStateOf<String?>(null) }
    var showQr by remember { mutableStateOf(false) }
    var confirm by remember { mutableStateOf<LoginRequestItem?>(null) }
    val scope = rememberCoroutineScope()

    fun refresh() {
        scope.launch {
            try {
                requests = Api.listLoginRequests().requests
            } catch (e: Exception) {
                error = e.message
            }
        }
    }

    LaunchedEffect(Unit) {
        refresh()
        while (true) {
            delay(10_000)
            refresh()
        }
    }

    fun decide(item: LoginRequestItem, approve: Boolean) {
        scope.launch {
            busyId = item.id
            try {
                if (approve) Api.approveLoginRequest(item.id) else Api.denyLoginRequest(item.id)
                requests = requests.filter { it.id != item.id }
                notice = if (approve) "Login approved — the browser is signed in."
                else "Login denied."
            } catch (e: Exception) {
                error = e.message
                refresh()
            } finally {
                busyId = null
                confirm = null
            }
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Prism Defender") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
                actions = {
                    IconButton(onClick = { showQr = true }) {
                        Icon(Icons.Default.QrCodeScanner, contentDescription = "Scan login QR")
                    }
                },
            )
        },
        bottomBar = { PrismBottomBar("defender", tabs) },
    ) { padding ->
        Column(Modifier.fillMaxSize().padding(padding).padding(16.dp)) {
            Text(
                "Approve sign-in requests from a Prism web browser. " +
                    "Only approve if YOU started the login.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            Spacer(Modifier.height(12.dp))
            notice?.let {
                Text(it, color = MaterialTheme.colorScheme.primary)
                Spacer(Modifier.height(8.dp))
            }
            error?.let {
                Text(it, color = MaterialTheme.colorScheme.error)
                Spacer(Modifier.height(8.dp))
            }
            if (requests.isEmpty()) {
                Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    Text(
                        "No pending login requests",
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            } else {
                LazyColumn(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    items(requests, key = { it.id }) { item ->
                        Card {
                            Row(
                                Modifier.fillMaxWidth().padding(12.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Column(Modifier.weight(1f)) {
                                    Text("Web login request", style = MaterialTheme.typography.titleSmall)
                                    Text(
                                        item.created_at,
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                }
                                if (busyId == item.id) {
                                    CircularProgressIndicator(Modifier.size(20.dp), strokeWidth = 2.dp)
                                } else {
                                    TextButton(onClick = { confirm = item }) {
                                        Text("Review")
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    confirm?.let { item ->
        AlertDialog(
            onDismissRequest = { confirm = null },
            title = { Text("Approve login?") },
            text = {
                Text(
                    "A browser is trying to sign in to Prism. " +
                        "Approving logs it in as your account on this phone. " +
                        "Only approve if you started this login yourself."
                )
            },
            confirmButton = {
                TextButton(onClick = { decide(item, true) }) {
                    Text("Approve", color = MaterialTheme.colorScheme.primary)
                }
            },
            dismissButton = {
                TextButton(onClick = { decide(item, false) }) {
                    Text("Deny", color = MaterialTheme.colorScheme.error)
                }
            },
        )
    }

    if (showQr) {
        QrScannerDialog(
            onResult = { text ->
                showQr = false
                scope.launch {
                    try {
                        val obj = Json.parseToJsonElement(text).jsonObject
                        if (obj["type"]?.jsonPrimitive?.content != "prism-login") {
                            throw Exception("Not a Prism login QR")
                        }
                        val rid = obj["id"]?.jsonPrimitive?.content
                            ?: throw Exception("Missing request id")
                        val fresh = Api.listLoginRequests().requests
                        fresh.firstOrNull { it.id == rid }?.let { confirm = it }
                            ?: run { error = "That login request expired or was already decided." }
                    } catch (e: Exception) {
                        error = "Scan failed: ${e.message}"
                    }
                }
            },
            onDismiss = { showQr = false },
        )
    }
}

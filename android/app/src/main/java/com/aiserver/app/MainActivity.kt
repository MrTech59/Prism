package com.aiserver.app

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.QrCodeScanner
import androidx.compose.material.icons.filled.Search
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.navigation.NavType
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.rememberNavController
import androidx.navigation.navArgument
import com.aiserver.app.data.Api
import com.aiserver.app.data.Discovery
import com.aiserver.app.data.ShareBus
import com.aiserver.app.ui.ChatScreen
import com.aiserver.app.ui.QrScannerDialog
import com.aiserver.app.ui.ConversationsScreen
import com.aiserver.app.ui.LibraryScreen
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        captureShare(intent)
        val prefs = getSharedPreferences("ai_prefs", MODE_PRIVATE)
        Api.baseUrl = prefs.getString("base_url", Api.baseUrl) ?: Api.baseUrl
        Api.token = prefs.getString("api_token", "") ?: ""
        setContent {
            var darkTheme by remember { mutableStateOf(prefs.getBoolean("dark_theme", true)) }
            MaterialTheme(
                colorScheme = if (darkTheme) {
                    darkColorScheme(primary = Color(0xFF10A37F))
                } else {
                    lightColorScheme(primary = Color(0xFF10A37F))
                },
            ) {
                Surface(modifier = Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
                    AIApp(
                        prefs,
                        darkTheme = darkTheme,
                        onToggleTheme = {
                            darkTheme = !darkTheme
                            prefs.edit().putBoolean("dark_theme", darkTheme).apply()
                        },
                    )
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        captureShare(intent)
    }

    private fun captureShare(intent: Intent?) {
        if (intent?.action == Intent.ACTION_SEND && intent.type == "text/plain") {
            intent.getStringExtra(Intent.EXTRA_TEXT)?.let { ShareBus.pending = it }
        }
    }
}

@Composable
fun AIApp(
    prefs: android.content.SharedPreferences,
    darkTheme: Boolean,
    onToggleTheme: () -> Unit,
) {
    var loggedIn by remember { mutableStateOf(Api.token.isNotEmpty()) }
    val nav = rememberNavController()
    val scope = rememberCoroutineScope()

    // Share-to-Prism: a pending share opens a fresh chat once logged in.
    LaunchedEffect(loggedIn) {
        val shared = ShareBus.pending
        if (loggedIn && !shared.isNullOrBlank()) {
            try {
                val c = Api.createConversation()
                nav.navigate("chat/${c.id}")
            } catch (_: Exception) { /* ShareBus.pending survives for next launch */ }
        }
    }

    if (!loggedIn) {
        LoginScreen(prefs = prefs, onLogin = {
            loggedIn = true
        })
        return
    }

    // Tab switching: pop to an existing destination when possible so screens
    // aren't recreated; otherwise push. No saveState/restoreState serialization.
    fun switchTab(route: String) {
        val exists = runCatching { nav.getBackStackEntry(route) }.isSuccess
        if (exists) {
            nav.popBackStack(route, inclusive = false)
        } else {
            nav.navigate(route) { launchSingleTop = true }
        }
    }

    val tabs = com.aiserver.app.ui.TabActions(
        chats = { switchTab("conversations") },
        defender = { switchTab("defender") },
        alerts = { switchTab("alerts") },
        settings = { switchTab("settings") },
    )

    NavHost(
        navController = nav,
        startDestination = "conversations",
        enterTransition = { androidx.compose.animation.EnterTransition.None },
        exitTransition = { androidx.compose.animation.ExitTransition.None },
        popEnterTransition = { androidx.compose.animation.EnterTransition.None },
        popExitTransition = { androidx.compose.animation.ExitTransition.None },
    ) {
        composable("conversations") {
            ConversationsScreen(
                onOpen = { id -> nav.navigate("chat/$id") },
                onNewChat = { id -> nav.navigate("chat/$id") { popUpTo("conversations") } },
                onLibrary = { nav.navigate("library") },
                tabs = tabs,
                darkTheme = darkTheme,
                onToggleTheme = onToggleTheme,
                onLogout = {
                    scope.launch {
                        Api.logout()
                        Api.token = ""
                        prefs.edit()
                            .remove("api_token")
                            .remove("username")
                            .apply()
                        loggedIn = false
                    }
                },
                username = prefs.getString("username", "") ?: "",
            )
        }
        composable(
            "chat/{id}",
            arguments = listOf(navArgument("id") { type = NavType.IntType }),
        ) { entry ->
            ChatScreen(
                conversationId = entry.arguments?.getInt("id") ?: 0,
                onBack = { nav.popBackStack() },
                onOpenLibrary = { nav.navigate("library_pick") },
            )
        }
        composable("library") {
            com.aiserver.app.ui.LibraryScreen(pickMode = false, onBack = { nav.popBackStack() })
        }
        composable("defender") {
            com.aiserver.app.ui.DefenderScreen(onBack = { nav.popBackStack() }, tabs = tabs)
        }
        composable("alerts") {
            com.aiserver.app.ui.AlertsScreen(
                onBack = { nav.popBackStack() },
                onOpen = { id -> nav.navigate("chat/$id") },
                tabs = tabs,
            )
        }
        composable("settings") {
            com.aiserver.app.ui.SettingsScreen(onBack = { nav.popBackStack() }, tabs = tabs)
        }
        composable("library_pick") {
            com.aiserver.app.ui.LibraryScreen(pickMode = true, onBack = { nav.popBackStack() })
        }
    }
}

@Composable
fun LoginScreen(prefs: android.content.SharedPreferences, onLogin: () -> Unit) {
    var url by remember { mutableStateOf(Api.baseUrl) }
    var token by remember { mutableStateOf(Api.token) }
    var username by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var useAccount by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    var searching by remember { mutableStateOf(false) }
    var searchMsg by remember { mutableStateOf<String?>(null) }
    var useHttps by remember { mutableStateOf(true) }
    var foundServers by remember { mutableStateOf(listOf<String>()) }
    var showQrScan by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(24.dp)
            .verticalScroll(rememberScrollState()),
        verticalArrangement = Arrangement.Center,
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Icon(
            Icons.Default.AutoAwesome,
            contentDescription = null,
            tint = MaterialTheme.colorScheme.primary,
            modifier = Modifier.size(48.dp),
        )
        Spacer(Modifier.height(8.dp))
        Text("Prism", style = MaterialTheme.typography.headlineMedium)
        Spacer(Modifier.height(24.dp))
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            OutlinedTextField(
                value = url,
                onValueChange = { url = it; searchMsg = null },
                label = { Text("Server URL") },
                singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
                modifier = Modifier.weight(1f),
            )
            Button(
                enabled = !searching,
                onClick = {
                    searching = true
                    searchMsg = null
                    foundServers = emptyList()
                    scope.launch {
                        try {
                            Discovery.find(secure = useHttps) { u ->
                                foundServers = foundServers + u
                            }
                            if (foundServers.isEmpty()) {
                                searchMsg = "No Prism server found on this network"
                            }
                        } catch (e: Exception) {
                            searchMsg = "Search failed: ${e.message}"
                        } finally {
                            searching = false
                        }
                    }
                },
            ) {
                if (searching) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(18.dp),
                        strokeWidth = 2.dp,
                    )
                } else {
                    Icon(Icons.Default.Search, contentDescription = "Search for server")
                }
            }
        }
        if (searching || foundServers.isNotEmpty() || searchMsg != null) {
            Spacer(Modifier.height(12.dp))
            DiscoveryPanel(
                searching = searching,
                servers = foundServers,
                useHttps = useHttps,
                onUseHttpsChange = { useHttps = it },
                onPick = {
                    url = it
                    searchMsg = null
                },
            )
        }
        searchMsg?.let {
            Spacer(Modifier.height(4.dp))
            Text(it, style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.error)
        }
        Spacer(Modifier.height(8.dp))
        TextButton(onClick = { showQrScan = true }, enabled = !busy) {
            Icon(
                Icons.Default.QrCodeScanner,
                contentDescription = null,
                modifier = Modifier.size(16.dp),
            )
            Spacer(Modifier.width(6.dp))
            Text("Scan pairing QR")
        }
        Spacer(Modifier.height(12.dp))

        if (useAccount) {
            OutlinedTextField(
                value = username,
                onValueChange = { username = it },
                label = { Text("Username") },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(12.dp))
            OutlinedTextField(
                value = password,
                onValueChange = { password = it },
                label = { Text("Password") },
                singleLine = true,
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(12.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Button(
                    enabled = !busy && url.isNotBlank() && username.isNotBlank() && password.isNotBlank(),
                    onClick = {
                        busy = true; error = null
                        Api.baseUrl = url.trim()
                        scope.launch {
                            try {
                                val r = Api.login(username.trim(), password)
                                Api.token = r.token
                                prefs.edit()
                                    .putString("api_token", Api.token)
                                    .putString("base_url", Api.baseUrl)
                                    .putString("username", r.user.username)
                                    .apply()
                                onLogin()
                            } catch (e: Exception) {
                                error = e.message ?: "Login failed"
                            } finally { busy = false }
                        }
                    },
                    modifier = Modifier.weight(1f),
                ) { Text(if (busy) "Signing in…" else "Sign in") }
                OutlinedButton(
                    enabled = !busy && url.isNotBlank() && username.isNotBlank() && password.length >= 8,
                    onClick = {
                        busy = true; error = null
                        Api.baseUrl = url.trim()
                        scope.launch {
                            try {
                                val r = Api.register(username.trim(), password)
                                Api.token = r.token
                                prefs.edit()
                                    .putString("api_token", Api.token)
                                    .putString("base_url", Api.baseUrl)
                                    .putString("username", r.user.username)
                                    .apply()
                                onLogin()
                            } catch (e: Exception) {
                                error = e.message ?: "Registration failed"
                            } finally { busy = false }
                        }
                    },
                    modifier = Modifier.weight(1f),
                ) { Text("Register") }
            }
        } else {
            OutlinedTextField(
                value = token,
                onValueChange = { token = it },
                label = { Text("API token") },
                singleLine = true,
                visualTransformation = PasswordVisualTransformation(),
                modifier = Modifier.fillMaxWidth(),
            )
            Spacer(Modifier.height(16.dp))
            Button(
                enabled = !busy && url.isNotBlank() && token.isNotBlank(),
                onClick = {
                    busy = true
                    error = null
                    Api.baseUrl = url.trim()
                    Api.token = token.trim()
                    scope.launch {
                        try {
                            val me = Api.me()
                            prefs.edit()
                                .putString("api_token", Api.token)
                                .putString("base_url", Api.baseUrl)
                                .putString("username", me.username)
                                .apply()
                            onLogin()
                        } catch (e: Exception) {
                            val msg = e.message.orEmpty()
                            error = if (msg.startsWith("HTTP 401") || msg.startsWith("HTTP 403")) {
                                "Invalid token"
                            } else {
                                "Cannot reach server: ${msg.ifBlank { "unknown" }}"
                            }
                        } finally { busy = false }
                    }
                },
                modifier = Modifier.fillMaxWidth(),
            ) { Text(if (busy) "Connecting…" else "Connect") }
        }

        Spacer(Modifier.height(12.dp))
        TextButton(onClick = { useAccount = !useAccount; error = null }) {
            Text(if (useAccount) "Use server token instead" else "Use account login instead")
        }
        error?.let {
            Spacer(Modifier.height(8.dp))
            Text(it, color = MaterialTheme.colorScheme.error)
        }
    }

    if (showQrScan) {
        QrScannerDialog(
            onResult = { text ->
                showQrScan = false
                scope.launch {
                    busy = true
                    error = null
                    try {
                        val obj = Json.parseToJsonElement(text).jsonObject
                        if (obj["type"]?.jsonPrimitive?.content != "prism-pair") {
                            throw Exception("Not a Prism pairing code")
                        }
                        val purl = obj["url"]?.jsonPrimitive?.content
                            ?: throw Exception("Pairing code missing URL")
                        val pcode = obj["code"]?.jsonPrimitive?.content
                            ?: throw Exception("Pairing code missing code")
                        Api.baseUrl = purl.trim().trimEnd('/')
                        val r = Api.pair(pcode)
                        Api.token = r.token
                        prefs.edit()
                            .putString("api_token", Api.token)
                            .putString("base_url", Api.baseUrl)
                            .putString("username", r.user.username)
                            .apply()
                        onLogin()
                    } catch (e: Exception) {
                        error = "Pairing failed: ${e.message}"
                    } finally {
                        busy = false
                    }
                }
            },
            onDismiss = { showQrScan = false },
        )
    }
}

@Composable
private fun DiscoveryPanel(
    searching: Boolean,
    servers: List<String>,
    useHttps: Boolean,
    onUseHttpsChange: (Boolean) -> Unit,
    onPick: (String) -> Unit,
) {
    Surface(
        shape = MaterialTheme.shapes.medium,
        color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(16.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            RadarSearch(active = searching)
            if (searching) {
                Text("Searching for Prism servers…", style = MaterialTheme.typography.bodySmall)
            }
            Spacer(Modifier.height(8.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Use HTTPS", style = MaterialTheme.typography.bodyMedium)
                Spacer(Modifier.width(8.dp))
                Switch(
                    checked = useHttps,
                    onCheckedChange = onUseHttpsChange,
                    enabled = !searching,
                )
            }
            if (servers.isNotEmpty()) {
                Spacer(Modifier.height(8.dp))
                servers.forEach { server ->
                    Text(
                        server,
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.primary,
                        modifier = Modifier
                            .fillMaxWidth()
                            .clickable { onPick(server) }
                            .padding(vertical = 6.dp),
                    )
                }
            }
        }
    }
}

@Composable
private fun RadarSearch(active: Boolean) {
    val accent = MaterialTheme.colorScheme.primary
    Box(Modifier.size(120.dp), contentAlignment = Alignment.Center) {
        if (active) {
            val transition = rememberInfiniteTransition(label = "radar")
            repeat(3) { i ->
                val phase by transition.animateFloat(
                    initialValue = 0f,
                    targetValue = 1f,
                    animationSpec = infiniteRepeatable(
                        animation = tween(durationMillis = 1800, delayMillis = i * 600, easing = LinearEasing),
                        repeatMode = RepeatMode.Restart,
                    ),
                    label = "ring$i",
                )
                Canvas(Modifier.fillMaxSize()) {
                    drawCircle(
                        color = accent.copy(alpha = (1f - phase) * 0.8f),
                        radius = (size.minDimension / 2) * phase,
                        style = Stroke(width = 3.dp.toPx()),
                    )
                }
            }
        }
        Icon(
            Icons.Default.AutoAwesome,
            contentDescription = null,
            tint = accent,
            modifier = Modifier.size(40.dp),
        )
    }
}

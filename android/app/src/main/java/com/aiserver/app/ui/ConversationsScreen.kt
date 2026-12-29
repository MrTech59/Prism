package com.aiserver.app.ui

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.ExitToApp
import androidx.compose.material.icons.filled.Folder
import androidx.compose.material.icons.filled.DarkMode
import androidx.compose.material.icons.filled.LightMode
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.VerifiedUser
import androidx.compose.material.icons.filled.Chat
import androidx.compose.material.icons.filled.Notifications
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.aiserver.app.data.Api
import com.aiserver.app.data.Conversation
import com.aiserver.app.data.NotificationItem
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConversationsScreen(
    onOpen: (Int) -> Unit,
    onNewChat: (Int) -> Unit,
    onLibrary: () -> Unit,
    onDefender: () -> Unit = {},
    onLogout: () -> Unit = {},
    username: String = "",
    darkTheme: Boolean = true,
    onToggleTheme: () -> Unit = {},
) {
    var convs by remember { mutableStateOf<List<Conversation>>(emptyList()) }
    var showServerSettings by remember { mutableStateOf(false) }
    var notifications by remember { mutableStateOf<List<NotificationItem>>(emptyList()) }
    var unreadCount by remember { mutableStateOf(0) }
    var showNotifications by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    fun refresh() {
        scope.launch {
            convs = try { Api.listConversations() } catch (_: Exception) { emptyList() }
        }
    }
    fun refreshNotifications() {
        scope.launch {
            try {
                val n = Api.listNotifications()
                notifications = n.items
                unreadCount = n.unread
            } catch (_: Exception) { }
        }
    }
    LaunchedEffect(Unit) {
        refresh()
        refreshNotifications()
        while (true) { delay(60_000); refreshNotifications() }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Icon(
                            Icons.Default.AutoAwesome,
                            null,
                            tint = MaterialTheme.colorScheme.primary,
                            modifier = Modifier.size(22.dp),
                        )
                        Spacer(Modifier.width(8.dp))
                        Text("Prism")
                        if (username.isNotBlank()) {
                            Spacer(Modifier.width(6.dp))
                            Text(
                                "· $username",
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                    }
                },
                actions = {
                    IconButton(onClick = onToggleTheme) {
                        Icon(
                            if (darkTheme) Icons.Default.LightMode else Icons.Default.DarkMode,
                            contentDescription = "Toggle theme",
                        )
                    }
                    IconButton(onClick = onLibrary) {
                        Icon(Icons.Default.Folder, contentDescription = "Attachment library")
                    }
                    IconButton(onClick = onLogout) {
                        Icon(Icons.Default.ExitToApp, contentDescription = "Sign out")
                    }
                },
            )
        },
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = true,
                    onClick = { },
                    icon = { Icon(Icons.Default.Chat, contentDescription = null) },
                    label = { Text("Chats") },
                )
                NavigationBarItem(
                    selected = false,
                    onClick = onDefender,
                    icon = { Icon(Icons.Default.VerifiedUser, contentDescription = null) },
                    label = { Text("Defender") },
                )
                NavigationBarItem(
                    selected = false,
                    onClick = { showNotifications = true; refreshNotifications() },
                    icon = {
                        BadgedBox(
                            badge = {
                                if (unreadCount > 0) Badge { Text("$unreadCount") }
                            },
                        ) {
                            Icon(Icons.Default.Notifications, contentDescription = null)
                        }
                    },
                    label = { Text("Alerts") },
                )
                NavigationBarItem(
                    selected = false,
                    onClick = { showServerSettings = true },
                    icon = { Icon(Icons.Default.Settings, contentDescription = null) },
                    label = { Text("Settings") },
                )
            }
        },
        floatingActionButton = {
            FloatingActionButton(onClick = {
                scope.launch {
                    try {
                        val c = Api.createConversation()
                        refresh()
                        onNewChat(c.id)
                    } catch (_: Exception) { }
                }
            }) { Icon(Icons.Default.Add, contentDescription = "New chat") }
        },
    ) { padding ->
        if (convs.isEmpty()) {
            Box(Modifier.fillMaxSize().padding(padding), contentAlignment = Alignment.Center) {
                Text("No conversations yet", color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        } else {
            LazyColumn(Modifier.fillMaxSize().padding(padding)) {
                items(convs, key = { it.id }) { c ->
                    ListItem(
                        headlineContent = { Text(c.title.ifBlank { "New chat" }) },
                        supportingContent = { Text(c.updated_at.take(16), style = MaterialTheme.typography.bodySmall) },
                        trailingContent = {
                            IconButton(onClick = {
                                scope.launch {
                                    Api.deleteConversation(c.id)
                                    refresh()
                                }
                            }) { Icon(Icons.Default.Delete, contentDescription = "Delete", tint = MaterialTheme.colorScheme.error) }
                        },
                        modifier = Modifier.animateItem().clickable { onOpen(c.id) },
                    )
                    HorizontalDivider()
                }
            }
        }
    }

    if (showServerSettings) {
        ServerSettingsDialog(onDismiss = { showServerSettings = false })
    }

    if (showNotifications) {
        AlertDialog(
            onDismissRequest = { showNotifications = false },
            title = {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("Notifications")
                    Spacer(Modifier.weight(1f))
                    TextButton(onClick = {
                        scope.launch {
                            try { Api.markAllNotificationsRead() } catch (_: Exception) { }
                            refreshNotifications()
                        }
                    }) { Text("Mark all read") }
                }
            },
            text = {
                if (notifications.isEmpty()) {
                    Text("No notifications", color = MaterialTheme.colorScheme.onSurfaceVariant)
                } else {
                    LazyColumn(Modifier.heightIn(max = 420.dp)) {
                        items(notifications, key = { it.id }) { n ->
                            Column(
                                Modifier
                                    .fillMaxWidth()
                                    .clickable(enabled = n.conversation_id != null) {
                                        scope.launch {
                                            try { Api.markNotificationRead(n.id) } catch (_: Exception) { }
                                            n.conversation_id?.let(onOpen)
                                            showNotifications = false
                                            refreshNotifications()
                                        }
                                    }
                                    .padding(vertical = 8.dp),
                            ) {
                                Text(
                                    n.title,
                                    style = MaterialTheme.typography.bodyMedium,
                                    fontWeight = if (n.read == 0) androidx.compose.ui.text.font.FontWeight.Bold else androidx.compose.ui.text.font.FontWeight.Normal,
                                )
                                if (n.body.isNotBlank()) {
                                    Text(
                                        n.body,
                                        style = MaterialTheme.typography.bodySmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                        maxLines = 3,
                                    )
                                }
                                Text(
                                    n.created_at.take(16),
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                )
                            }
                            HorizontalDivider()
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showNotifications = false }) { Text("Close") }
            },
        )
    }
}

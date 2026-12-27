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
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.aiserver.app.data.Api
import com.aiserver.app.data.Conversation
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConversationsScreen(
    onOpen: (Int) -> Unit,
    onNewChat: (Int) -> Unit,
    onLibrary: () -> Unit,
    onLogout: () -> Unit = {},
    username: String = "",
    darkTheme: Boolean = true,
    onToggleTheme: () -> Unit = {},
) {
    var convs by remember { mutableStateOf<List<Conversation>>(emptyList()) }
    var showServerSettings by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    fun refresh() {
        scope.launch {
            convs = try { Api.listConversations() } catch (_: Exception) { emptyList() }
        }
    }
    LaunchedEffect(Unit) { refresh() }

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
                    IconButton(onClick = { showServerSettings = true }) {
                        Icon(Icons.Default.Settings, contentDescription = "Server settings")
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
}

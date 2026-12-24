(function () {
  const loaders = {
    dashboard: () => window.loadDashboard(),
    kanban: () => window.loadDeals(),
    clients: () => window.loadClients(),
    equipment: () => window.loadEquipment(),
    sales_catalog: () => window.loadSalesEquipment(),
    warehouse: () => window.loadParts(),
    tasks: () => window.loadTasks(),
    users: () => window.loadUsers(),
    settings: () => window.loadAdminSettings(),
    marketing: () => {
      window.loadWhatsAppConfig();
      if (typeof window.loadWhatsAppChats === 'function') window.loadWhatsAppChats();
      window.loadWhatsAppLogs();
      if (typeof window.loadWhatsAppWebhookLogs === 'function') window.loadWhatsAppWebhookLogs();
    }
  };

  function load(tabName) {
    const loader = loaders[tabName];
    if (loader) return loader();
    return Promise.resolve();
  }

  window.SpecmashApp = window.SpecmashApp || {};
  window.SpecmashApp.pages = { load };
}());

// Container Apps environment on the VNet. The pipeline workers (one app per
// stage, scaling on queue depth), the backfill job and the chatbot are added
// in later build steps.

param location string
param name string
param infrastructureSubnetId string
param logAnalyticsWorkspaceName string
param internalOnly bool = true
param tags object

resource workspace 'Microsoft.OperationalInsights/workspaces@2022-10-01' existing = {
  name: logAnalyticsWorkspaceName
}

resource appsEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    vnetConfiguration: {
      infrastructureSubnetId: infrastructureSubnetId
      internal: internalOnly
    }
    workloadProfiles: [
      { name: 'Consumption', workloadProfileType: 'Consumption' }
    ]
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: workspace.properties.customerId
        sharedKey: workspace.listKeys().primarySharedKey
      }
    }
    zoneRedundant: false
  }
}

output environmentId string = appsEnv.id
output defaultDomain string = appsEnv.properties.defaultDomain

// PM advisor: Azure foundation (build plan component 1).
//
// Deploys into one resource group:
//   network      VNet, subnets, private DNS zones
//   monitoring   Log Analytics + Application Insights
//   identities   one managed identity for the pipeline, one for the chatbot
//   storage      Blob Storage for raw PDF copies (versioned, immutable), private endpoint
//   servicebus   one queue per pipeline stage, with dead-lettering
//   keyvault     Simplifier credentials and the Graph certificate go here (none created)
//   postgres     PostgreSQL 16 Flexible Server with pgvector, private network, Entra-only sign-in
//   registry     container images for the workers and chatbot
//   containerapps  the Container Apps environment the workers and chatbot run in
//   alerts       dead letters, ops-check alerts, a stale-check alert, optional budget
//
// Workers, the chatbot app and their container images come in later build steps.
//
//   az deployment group create -g <rg> -f infra/main.bicep -p infra/main.parameters.json

targetScope = 'resourceGroup'

@description('Azure region for every resource.')
param location string = resourceGroup().location

@description('Short prefix for resource names, lower case letters and digits.')
@maxLength(8)
param namePrefix string = 'pmadv'

@description('Environment name, such as dev, test or prod.')
@allowed([ 'dev', 'test', 'prod' ])
param environmentName string = 'dev'

@description('Object ID of the Entra user or group that administers the database.')
param postgresAdminObjectId string

@description('Display name (user principal name or group name) of that Entra admin.')
param postgresAdminPrincipalName string

@allowed([ 'User', 'Group', 'ServicePrincipal' ])
param postgresAdminPrincipalType string = 'Group'

@description('Database compute size. Burstable B2s is enough for the sample and the first 1,000 documents.')
param postgresSkuName string = 'Standard_B2s'

@allowed([ 'Burstable', 'GeneralPurpose', 'MemoryOptimized' ])
param postgresTier string = 'Burstable'

param postgresStorageGb int = 64

@description('Zone-redundant high availability for the database. Off for dev.')
param postgresHighAvailability bool = false

@description('Service Bus tier. Premium is needed for a private endpoint; Standard uses Entra-only access over a public endpoint.')
@allowed([ 'Standard', 'Premium' ])
param serviceBusSku string = 'Standard'

@description('Address space for the VNet.')
param vnetAddressPrefix string = '10.40.0.0/16'

@description('E-mail addresses for pipeline alerts (dead letters, review backlog, Graph access, sweeps).')
param alertEmails array = []

@description('Monthly budget for the resource group, in the subscription currency. 0 means no budget.')
param monthlyBudget int = 0

@description('First day of the budget period, yyyy-MM-01. Needed when monthlyBudget is set.')
param budgetStartDate string = ''

param tags object = {
  app: 'pm-advisor'
  environment: environmentName
}

var suffix = substring(uniqueString(resourceGroup().id, namePrefix, environmentName), 0, 6)
var base = '${namePrefix}-${environmentName}'

module network 'modules/network.bicep' = {
  name: 'network'
  params: {
    location: location
    name: 'vnet-${base}'
    addressPrefix: vnetAddressPrefix
    postgresServerName: 'psql-${base}-${suffix}'
    serviceBusPrivate: serviceBusSku == 'Premium'
    tags: tags
  }
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    workspaceName: 'log-${base}'
    appInsightsName: 'appi-${base}'
    publisherPrincipalIds: [
      identities.outputs.chatbotPrincipalId
    ]
    tags: tags
  }
}

module identities 'modules/identities.bicep' = {
  name: 'identities'
  params: {
    location: location
    pipelineName: 'id-${base}-pipeline'
    chatbotName: 'id-${base}-chatbot'
    tags: tags
  }
}

module storage 'modules/storage.bicep' = {
  name: 'storage'
  params: {
    location: location
    name: take('st${namePrefix}${environmentName}${suffix}', 24)
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    blobDnsZoneId: network.outputs.blobDnsZoneId
    pipelinePrincipalId: identities.outputs.pipelinePrincipalId
    chatbotPrincipalId: identities.outputs.chatbotPrincipalId
    tags: tags
  }
}

module servicebus 'modules/servicebus.bicep' = {
  name: 'servicebus'
  params: {
    location: location
    name: 'sb-${base}-${suffix}'
    sku: serviceBusSku
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    serviceBusDnsZoneId: network.outputs.serviceBusDnsZoneId
    pipelinePrincipalId: identities.outputs.pipelinePrincipalId
    tags: tags
  }
}

module keyvault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  params: {
    location: location
    name: take('kv-${namePrefix}-${environmentName}-${suffix}', 24)
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    vaultDnsZoneId: network.outputs.vaultDnsZoneId
    readerPrincipalIds: [
      identities.outputs.pipelinePrincipalId
      identities.outputs.chatbotPrincipalId
    ]
    tags: tags
  }
}

module postgres 'modules/postgres.bicep' = {
  name: 'postgres'
  params: {
    location: location
    name: 'psql-${base}-${suffix}'
    skuName: postgresSkuName
    tier: postgresTier
    storageGb: postgresStorageGb
    highAvailability: postgresHighAvailability
    delegatedSubnetId: network.outputs.postgresSubnetId
    privateDnsZoneId: network.outputs.postgresDnsZoneId
    adminObjectId: postgresAdminObjectId
    adminPrincipalName: postgresAdminPrincipalName
    adminPrincipalType: postgresAdminPrincipalType
    tags: tags
  }
}

module registry 'modules/registry.bicep' = {
  name: 'registry'
  params: {
    location: location
    name: take('cr${namePrefix}${environmentName}${suffix}', 50)
    pullPrincipalIds: [
      identities.outputs.pipelinePrincipalId
      identities.outputs.chatbotPrincipalId
    ]
    tags: tags
  }
}

module containerapps 'modules/containerapps.bicep' = {
  name: 'containerapps'
  params: {
    location: location
    name: 'cae-${base}'
    infrastructureSubnetId: network.outputs.appsSubnetId
    logAnalyticsWorkspaceName: monitoring.outputs.workspaceName
    tags: tags
  }
}

module alerts 'modules/alerts.bicep' = {
  name: 'alerts'
  params: {
    location: location
    namePrefix: base
    serviceBusNamespaceName: 'sb-${base}-${suffix}'
    logAnalyticsWorkspaceId: monitoring.outputs.workspaceId
    alertEmails: alertEmails
    monthlyBudget: monthlyBudget
    budgetStartDate: budgetStartDate
    tags: tags
  }
  dependsOn: [ servicebus ]
}

output postgresHost string = postgres.outputs.fqdn
output postgresDatabase string = postgres.outputs.databaseName
output storageAccount string = storage.outputs.name
output rawDocumentsContainer string = storage.outputs.rawContainerName
output serviceBusNamespace string = servicebus.outputs.namespaceFqdn
output serviceBusQueues array = servicebus.outputs.queueNames
output keyVaultUri string = keyvault.outputs.uri
output containerRegistry string = registry.outputs.loginServer
output containerAppsEnvironmentId string = containerapps.outputs.environmentId
output appInsightsConnectionString string = monitoring.outputs.appInsightsConnectionString
output pipelineIdentityClientId string = identities.outputs.pipelineClientId
output pipelineIdentityName string = identities.outputs.pipelineName
output chatbotIdentityClientId string = identities.outputs.chatbotClientId
output chatbotIdentityName string = identities.outputs.chatbotName

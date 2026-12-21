// One queue per pipeline stage. Messages carry only document_id and stage.
// After 5 failed deliveries a message moves to the queue's dead-letter
// queue, which the ops dashboard alerts on.

import { roleIds } from 'roles.bicep'

param location string
param name string
@allowed([ 'Standard', 'Premium' ])
param sku string
param privateEndpointSubnetId string
param serviceBusDnsZoneId string
param pipelinePrincipalId string
param tags object

var stages = [
  'land'
  'text-layout'
  'classify'
  'match'
  'table-parse'
  'field-extract'
  'validate'
  'publish'
  'chunk-embed'
]

resource namespace 'Microsoft.ServiceBus/namespaces@2021-11-01' = {
  name: name
  location: location
  tags: tags
  sku: { name: sku, tier: sku, capacity: sku == 'Premium' ? 1 : null }
  properties: {
    disableLocalAuth: true          // Entra ID only, no connection strings
    minimumTlsVersion: '1.2'
    publicNetworkAccess: sku == 'Premium' ? 'Disabled' : 'Enabled'
  }
}

resource queues 'Microsoft.ServiceBus/namespaces/queues@2021-11-01' = [for s in stages: {
  parent: namespace
  name: s
  properties: {
    maxDeliveryCount: 5
    lockDuration: 'PT5M'
    defaultMessageTimeToLive: 'P14D'
    deadLetteringOnMessageExpiration: true
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT1H'
  }
}]

resource endpoint 'Microsoft.Network/privateEndpoints@2023-09-01' = if (sku == 'Premium') {
  name: 'pe-${name}'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: 'namespace'
        properties: { privateLinkServiceId: namespace.id, groupIds: [ 'namespace' ] }
      }
    ]
  }
}

resource endpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2023-09-01' = if (sku == 'Premium') {
  parent: endpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [ { name: 'servicebus', properties: { privateDnsZoneId: serviceBusDnsZoneId } } ]
  }
}

var pipelineRoles = [ roleIds.serviceBusDataSender, roleIds.serviceBusDataReceiver ]

resource roleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for r in pipelineRoles: {
  scope: namespace
  name: guid(namespace.id, pipelinePrincipalId, r)
  properties: {
    principalId: pipelinePrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', r)
  }
}]

output namespaceFqdn string = '${namespace.name}.servicebus.windows.net'
output queueNames array = stages

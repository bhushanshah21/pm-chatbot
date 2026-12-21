// Blob Storage for the immutable copies of source PDFs (pipeline stage 1).
// No shared keys, no public access; reached through a private endpoint.
// The pipeline writes; the chatbot reads and can mint short-lived user
// delegation SAS links for citations, issued only after the Simplifier check.

import { roleIds } from 'roles.bicep'

param location string
param name string
param privateEndpointSubnetId string
param blobDnsZoneId string
param pipelinePrincipalId string
param chatbotPrincipalId string
param rawContainerName string = 'raw-documents'
param tags object

resource account 'Microsoft.Storage/storageAccounts@2023-01-01' = {
  name: name
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_ZRS' }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: 'Disabled'
    networkAcls: { defaultAction: 'Deny', bypass: 'AzureServices' }
    // Needed at creation so containers can hold version-level immutability.
    immutableStorageWithVersioning: { enabled: true }
  }
}

resource blob 'Microsoft.Storage/storageAccounts/blobServices@2023-01-01' = {
  parent: account
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: { enabled: true, days: 30 }
    containerDeleteRetentionPolicy: { enabled: true, days: 30 }
  }
}

resource raw 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blob
  name: rawContainerName
  properties: {
    publicAccess: 'None'
    // Each version is write-once. Set and lock a retention period once the
    // records policy is known.
    immutableStorageWithVersioning: { enabled: true }
  }
}

resource endpoint 'Microsoft.Network/privateEndpoints@2023-09-01' = {
  name: 'pe-${name}-blob'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: 'blob'
        properties: { privateLinkServiceId: account.id, groupIds: [ 'blob' ] }
      }
    ]
  }
}

resource endpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2023-09-01' = {
  parent: endpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [ { name: 'blob', properties: { privateDnsZoneId: blobDnsZoneId } } ]
  }
}

var assignments = [
  { principalId: pipelinePrincipalId, role: roleIds.storageBlobDataContributor }
  { principalId: chatbotPrincipalId, role: roleIds.storageBlobDataReader }
  { principalId: chatbotPrincipalId, role: roleIds.storageBlobDelegator }
]

resource roleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in assignments: {
  scope: account
  name: guid(account.id, a.principalId, a.role)
  properties: {
    principalId: a.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.role)
  }
}]

output name string = account.name
output id string = account.id
output rawContainerName string = raw.name

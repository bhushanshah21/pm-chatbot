// Container registry for worker and chatbot images. Pulls use managed
// identities; the admin user stays off.

import { roleIds } from 'roles.bicep'

param location string
param name string
param pullPrincipalIds array
param tags object

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: name
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
  }
}

resource roleAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for p in pullPrincipalIds: {
  scope: registry
  name: guid(registry.id, p, roleIds.acrPull)
  properties: {
    principalId: p
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleIds.acrPull)
  }
}]

output loginServer string = registry.properties.loginServer
output id string = registry.id

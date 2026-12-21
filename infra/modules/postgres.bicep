// PostgreSQL 16 Flexible Server on a delegated subnet (no public endpoint),
// Entra ID sign-in only, with pgvector allow-listed. Schema, row-level
// security and roles come from db/migrations, not from here.

param location string
param name string
param skuName string
@allowed([ 'Burstable', 'GeneralPurpose', 'MemoryOptimized' ])
param tier string
param storageGb int
param highAvailability bool
param delegatedSubnetId string
param privateDnsZoneId string
param adminObjectId string
param adminPrincipalName string
@allowed([ 'User', 'Group', 'ServicePrincipal' ])
param adminPrincipalType string
param databaseName string = 'pm_advisor'
param tags object

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: name
  location: location
  tags: tags
  sku: { name: skuName, tier: tier }
  properties: {
    version: '16'
    storage: { storageSizeGB: storageGb, autoGrow: 'Enabled' }
    backup: { backupRetentionDays: 14, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: highAvailability ? 'ZoneRedundant' : 'Disabled' }
    network: {
      delegatedSubnetResourceId: delegatedSubnetId
      privateDnsZoneArmResourceId: privateDnsZoneId
      publicNetworkAccess: 'Disabled'
    }
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      passwordAuth: 'Disabled'
      tenantId: subscription().tenantId
    }
  }
}

resource admin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2024-08-01' = {
  parent: server
  name: adminObjectId
  properties: {
    principalName: adminPrincipalName
    principalType: adminPrincipalType
    tenantId: subscription().tenantId
  }
}

// Allow-list pgvector so migration 0001 can CREATE EXTENSION vector.
resource extensions 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2024-08-01' = {
  parent: server
  name: 'azure.extensions'
  properties: { value: 'VECTOR', source: 'user-override' }
  dependsOn: [ admin ]
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: server
  name: databaseName
  properties: { charset: 'UTF8', collation: 'en_US.utf8' }
  dependsOn: [ extensions ]
}

output fqdn string = server.properties.fullyQualifiedDomainName
output databaseName string = database.name
output id string = server.id

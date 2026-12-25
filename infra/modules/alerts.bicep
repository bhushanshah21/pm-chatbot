// Alerts for the pipeline (build plan component 14).
//
//   dead letters      Service Bus metric: any message in a dead-letter queue
//   ops alerts        Log Analytics: a line logged by `pm-advisor-ops check`
//                     with event alert_fired (review backlog over 2 business
//                     days, Graph auth failures, overdue sweep, lapsing
//                     subscription, stuck stages, eval drops, certificate expiry)
//   ops check stale   Log Analytics: no `ops_check_done` line for 2 hours, so
//                     the check itself is not running
//   monthly budget    Cost Management budget on the resource group (optional)
//
// All of them notify one action group (e-mail).

param location string
param namePrefix string
param serviceBusNamespaceName string
param logAnalyticsWorkspaceId string
@description('E-mail addresses that get the alerts. Empty: the action group exists with no receivers.')
param alertEmails array = []
@description('Monthly budget in the subscription currency. 0: no budget.')
param monthlyBudget int = 0
@description('First day of the budget, yyyy-MM-01. Needed when monthlyBudget is set.')
param budgetStartDate string = ''
param tags object

resource namespace 'Microsoft.ServiceBus/namespaces@2021-11-01' existing = {
  name: serviceBusNamespaceName
}

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-${namePrefix}-pipeline'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'pmadvops'
    enabled: true
    emailReceivers: [for (email, i) in alertEmails: {
      name: 'email-${i}'
      emailAddress: email
      useCommonAlertSchema: true
    }]
  }
}

resource deadLetters 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'alert-${namePrefix}-dead-letters'
  location: 'global'
  tags: tags
  properties: {
    description: 'A pipeline message went to a dead-letter queue after 5 failed deliveries.'
    severity: 1
    enabled: true
    scopes: [ namespace.id ]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          name: 'deadlettered'
          criterionType: 'StaticThresholdCriterion'
          metricName: 'DeadletteredMessages'
          metricNamespace: 'Microsoft.ServiceBus/namespaces'
          timeAggregation: 'Maximum'
          operator: 'GreaterThan'
          threshold: 0
          dimensions: [ { name: 'EntityName', operator: 'Include', values: [ '*' ] } ]
        }
      ]
    }
    actions: [ { actionGroupId: actionGroup.id } ]
  }
}

resource opsAlerts 'Microsoft.Insights/scheduledQueryRules@2021-08-01' = {
  name: 'alert-${namePrefix}-ops-check'
  location: location
  tags: tags
  properties: {
    displayName: 'PM advisor pipeline alert'
    description: 'pm-advisor-ops check found something wrong; the alert text is in the log line.'
    severity: 2
    enabled: true
    scopes: [ logAnalyticsWorkspaceId ]
    evaluationFrequency: 'PT15M'
    windowSize: 'PT15M'
    criteria: {
      allOf: [
        {
          query: 'ContainerAppConsoleLogs_CL | where Log_s has \'"event": "alert_fired"\' | extend a = parse_json(Log_s) | project TimeGenerated, alert = tostring(a.alert), severity = tostring(a.severity), message = tostring(a.message)'
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          dimensions: [ { name: 'alert', operator: 'Include', values: [ '*' ] } ]
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [ actionGroup.id ] }
  }
}

resource opsStale 'Microsoft.Insights/scheduledQueryRules@2021-08-01' = {
  name: 'alert-${namePrefix}-ops-check-stale'
  location: location
  tags: tags
  properties: {
    displayName: 'PM advisor ops check is not running'
    description: 'No ops check has finished in 2 hours, so the other pipeline alerts cannot fire.'
    severity: 2
    enabled: true
    scopes: [ logAnalyticsWorkspaceId ]
    evaluationFrequency: 'PT1H'
    windowSize: 'PT2H'
    criteria: {
      allOf: [
        {
          query: 'ContainerAppConsoleLogs_CL | where Log_s has \'"event": "ops_check_done"\''
          timeAggregation: 'Count'
          operator: 'LessThan'
          threshold: 1
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [ actionGroup.id ] }
  }
}

resource budget 'Microsoft.Consumption/budgets@2023-05-01' = if (monthlyBudget > 0) {
  name: 'budget-${namePrefix}'
  properties: {
    category: 'Cost'
    amount: monthlyBudget
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStartDate }
    notifications: {
      actual80: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 80
        thresholdType: 'Actual'
        contactGroups: [ actionGroup.id ]
      }
      forecast100: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 100
        thresholdType: 'Forecasted'
        contactGroups: [ actionGroup.id ]
      }
    }
  }
}

output actionGroupId string = actionGroup.id

CREATE TABLE Shop.Customer (
    Id INTEGER NOT NULL, Name VARCHAR(100) NOT NULL, Email VARCHAR(200) COLLATE EXACT, Phone VARCHAR(20),
    Status VARCHAR(10) DEFAULT 'new' NOT NULL, Created %Library.PosixTime DEFAULT OBJECTSCRIPT '##class(%Library.PosixTime).CurrentTimeStamp()',
    CONSTRAINT PK_Customer PRIMARY KEY (Id));
CREATE TABLE Shop.Product (Sku VARCHAR(30) NOT NULL, Title VARCHAR(200), Price NUMERIC(12,2) DEFAULT 0, Weight INTEGER, CONSTRAINT PK_Product PRIMARY KEY (Sku));
CREATE TABLE Shop.Orders (
    OrderId IDENTITY, CustomerId INTEGER NOT NULL, Sku VARCHAR(30), "Order" INTEGER, Placed DATE DEFAULT CURRENT_DATE, Note LONGVARCHAR,
    CONSTRAINT FK_Customer FOREIGN KEY (CustomerId) REFERENCES Shop.Customer (Id) ON DELETE CASCADE,
    CONSTRAINT FK_Product FOREIGN KEY (Sku) REFERENCES Shop.Product (Sku));
CREATE TABLE Shop.Sales (Day DATE, Amount NUMERIC(14,2), Units BIGINT) WITH STORAGETYPE = COLUMNAR;
CREATE INDEX IX_Name ON Shop.Customer (Name, Email);
CREATE BITMAP INDEX IX_Status ON Shop.Customer (Status);
CREATE UNIQUE INDEX UX_Email ON Shop.Customer (Email);
CREATE INDEX IX_Placed ON Shop.Orders (Placed) WITH DATA (CustomerId);
CREATE VIEW Shop.NewCustomers AS SELECT Id, Name FROM Shop.Customer WHERE Status = 'new';
CREATE VIEW Shop.ActiveNames AS SELECT Name FROM Shop.NewCustomers;

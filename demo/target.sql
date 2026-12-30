CREATE TABLE Shop.Customer (
    Id INTEGER NOT NULL, Name VARCHAR(50), Email VARCHAR(200) COLLATE EXACT, Fax VARCHAR(20),
    Status VARCHAR(10) DEFAULT 'none',
    CONSTRAINT PK_Customer PRIMARY KEY (Id));
CREATE TABLE Shop.Product (Sku VARCHAR(30) NOT NULL, Title VARCHAR(200), Price NUMERIC(10,2), Weight NUMERIC(8,3), CONSTRAINT PK_Product PRIMARY KEY (Sku));
CREATE TABLE Shop.OldLog (Id INTEGER, Text VARCHAR(500));
CREATE INDEX IX_Name ON Shop.Customer (Name);
CREATE VIEW Shop.NewCustomers AS SELECT Id FROM Shop.Customer;
INSERT INTO Shop.Customer (Id, Name, Email, Fax, Status) VALUES (1, 'Dana', 'dana@example.com', '555-0100', 'new');
INSERT INTO Shop.Customer (Id, Name, Email, Fax, Status) VALUES (2, 'Omer', 'omer@example.com', '555-0101', 'vip');
INSERT INTO Shop.Product (Sku, Title, Price, Weight) VALUES ('A-1', 'Lamp', 19.90, 1.25);
